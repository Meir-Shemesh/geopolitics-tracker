import asyncio
import unittest

from telethon.errors import FloodWaitError

from src.ingestion import fetch


class FakeClient:
    def __init__(self, behaviours, hang_disconnect=False, hang_connect=False):
        self.behaviours = list(behaviours)  # per call: "ok" | "hang" | "slow_progress" | "flood"
        self.calls = 0
        self.reconnects = 0
        self.hang_disconnect = hang_disconnect
        self.hang_connect = hang_connect

    async def download_media(self, message, file=None, progress_callback=None):
        mode = self.behaviours[self.calls]
        self.calls += 1
        if mode == "hang":
            await asyncio.sleep(3600)
        if mode == "slow_progress":  # slower than the stall limit overall, but never silent
            for i in range(6):
                await asyncio.sleep(0.05)
                progress_callback(i, 6)
            return "done"
        if mode == "flood":
            raise FloodWaitError(request=None, capture=7)
        return "done"

    async def disconnect(self):
        if self.hang_disconnect:
            await asyncio.sleep(3600)
        self.reconnects += 0.5

    async def connect(self):
        if self.hang_connect:
            await asyncio.sleep(3600)
        self.reconnects += 0.5


def run(coro):
    return asyncio.run(coro)


class StallGuardTest(unittest.TestCase):
    kw = dict(stall_seconds=0.2, poll_seconds=0.02, reconnect_timeout=0.2)

    def test_normal_download_is_untouched(self):
        c = FakeClient(["ok"])
        self.assertEqual(run(fetch.download_with_stall_guard(c, None, "x", **self.kw)), "done")
        self.assertEqual((c.calls, c.reconnects), (1, 0))

    def test_download_with_steady_progress_is_not_stalled(self):
        c = FakeClient(["slow_progress"])
        self.assertEqual(run(fetch.download_with_stall_guard(c, None, "x", **self.kw)), "done")

    def test_stuck_download_is_cancelled_reconnected_and_retried_once(self):
        c = FakeClient(["hang", "ok"])
        self.assertEqual(run(fetch.download_with_stall_guard(c, None, "x", **self.kw)), "done")
        self.assertEqual((c.calls, c.reconnects), (2, 1))

    def test_stuck_twice_gives_up_so_the_caller_can_skip_and_continue(self):
        c = FakeClient(["hang", "hang"])
        with self.assertRaises(fetch.DownloadStalled):
            run(fetch.download_with_stall_guard(c, None, "x", **self.kw))
        self.assertEqual(c.calls, 2)

    def test_stuck_download_gives_up_within_about_two_stall_windows(self):
        import time
        c = FakeClient(["hang", "hang"])
        t = time.monotonic()
        with self.assertRaises(fetch.DownloadStalled):
            run(fetch.download_with_stall_guard(c, None, "x", **self.kw))
        self.assertLess(time.monotonic() - t, 1.5)

    def test_flood_wait_still_reaches_the_caller_unchanged(self):
        c = FakeClient(["flood"])
        with self.assertRaises(FloodWaitError):
            run(fetch.download_with_stall_guard(c, None, "x", **self.kw))
        self.assertEqual(c.calls, 1)


    def test_hanging_disconnect_counts_as_a_stall_and_does_not_retry(self):
        import time
        c = FakeClient(["hang", "ok"], hang_disconnect=True)
        t = time.monotonic()
        with self.assertRaises(fetch.DownloadStalled):
            run(fetch.download_with_stall_guard(c, None, "x", **self.kw))
        self.assertEqual(c.calls, 1)  # never got as far as the second download
        self.assertLess(time.monotonic() - t, 1.5)

    def test_hanging_connect_counts_as_a_stall_and_does_not_retry(self):
        import time
        c = FakeClient(["hang", "ok"], hang_connect=True)
        t = time.monotonic()
        with self.assertRaises(fetch.DownloadStalled):
            run(fetch.download_with_stall_guard(c, None, "x", **self.kw))
        self.assertEqual(c.calls, 1)
        self.assertLess(time.monotonic() - t, 1.5)

    def test_constants_match_the_directive(self):
        self.assertEqual(fetch.DOWNLOAD_RECONNECT_TIMEOUT_SECONDS, 60)
        self.assertEqual(fetch.MAX_CONSECUTIVE_STALLS, 2)


class FakeMessage:
    def __init__(self, mid, name):
        from telethon.tl.types import DocumentAttributeFilename
        self.id = mid
        self.date = __import__("datetime").datetime(2026, 12, 20, 10, 0, tzinfo=__import__("datetime").timezone.utc)
        self.document = type("Doc", (), {"mime_type": "application/pdf",
                                         "attributes": [DocumentAttributeFilename(name)]})()


class FakeChannelClient:
    """modes per message id: ok | hang | boom (generic error)."""

    def __init__(self, messages, modes):
        self.messages, self.modes = messages, modes
        self.attempted = []

    async def get_entity(self, channel):
        return object()

    async def iter_messages(self, entity, limit=None):
        for m in self.messages:
            yield m

    async def download_media(self, message, file=None, progress_callback=None):
        self.attempted.append(message.id)
        mode = self.modes[message.id]
        if mode == "hang":
            with open(file, "wb") as f:  # a partial file is left behind
                f.write(b"%PDF-partial")
            await asyncio.sleep(3600)
        if mode == "boom":
            raise RuntimeError("telegram internal error")
        with open(file, "wb") as f:
            f.write(b"%PDF-complete")
        return file

    async def disconnect(self):
        pass

    async def connect(self):
        pass


class FetchChannelStallTest(unittest.TestCase):
    NAMES = ["The Guardian_1912.pdf", "The Daily Telegraph_1912.pdf", "Der Spiegel_1912.pdf",
             "Die Welt_1912.pdf", "Los Angeles Times_1912.pdf"]

    def setUp(self):
        import sqlite3
        import tempfile
        from pathlib import Path
        from unittest import mock
        from src.common import db
        self.db = db
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = sqlite3.connect(Path(self.tmp.name) / "t.db")
        self.conn.row_factory = sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        p = mock.patch.object(fetch, "RAW_DIR", Path(self.tmp.name) / "raw")
        p.start()
        self.addCleanup(p.stop)
        real = fetch.download_with_stall_guard

        async def fast(client, message, path):
            return await real(client, message, path, stall_seconds=0.1, poll_seconds=0.01, reconnect_timeout=0.1)

        p2 = mock.patch.object(fetch, "download_with_stall_guard", fast)
        p2.start()
        self.addCleanup(p2.stop)

    def _run(self, modes):
        for n in self.NAMES:
            self.assertIsNotNone(fetch.guess_newspaper(n), n)
        msgs = [FakeMessage(100 + i, n) for i, n in enumerate(self.NAMES)]
        ids = [m.id for m in msgs]
        client = FakeChannelClient(msgs, dict(zip(ids, modes)))
        stats = asyncio.run(fetch.fetch_channel(client, "chan", self.conn, limit=50))
        return stats, client, ids

    def test_one_stalled_file_is_skipped_not_registered_and_the_rest_continue(self):
        stats, client, ids = self._run(["ok", "hang", "ok", "ok", "ok"])
        self.assertEqual((stats["downloaded"], stats["skipped_download_failed"], stats["aborted_stalled"]), (4, 1, False))
        self.assertFalse(self.db.is_downloaded(self.conn, "chan", ids[1]))  # partial file never registered
        self.assertTrue(all(self.db.is_downloaded(self.conn, "chan", i) for i in ids if i != ids[1]))

    def test_two_stalled_files_in_a_row_end_the_fetch_normally(self):
        stats, client, ids = self._run(["ok", "hang", "hang", "ok", "ok"])
        self.assertTrue(stats["aborted_stalled"])
        self.assertEqual((stats["downloaded"], stats["skipped_download_failed"]), (1, 2))
        self.assertNotIn(ids[3], client.attempted)  # nothing is tried after the second stall
        self.assertTrue(self.db.is_downloaded(self.conn, "chan", ids[0]))  # what came down is kept
        self.assertFalse(self.db.is_downloaded(self.conn, "chan", ids[1]))
        self.assertFalse(self.db.is_downloaded(self.conn, "chan", ids[2]))

    def test_a_success_between_stalls_resets_the_count(self):
        stats, client, ids = self._run(["hang", "ok", "hang", "ok", "ok"])
        self.assertFalse(stats["aborted_stalled"])
        self.assertEqual((stats["downloaded"], stats["skipped_download_failed"]), (3, 2))

    def test_an_ordinary_failure_between_stalls_resets_the_count(self):
        stats, client, ids = self._run(["hang", "boom", "hang", "ok", "ok"])
        self.assertFalse(stats["aborted_stalled"])
        self.assertEqual((stats["downloaded"], stats["skipped_download_failed"]), (2, 3))

    def test_stalled_error_is_caught_by_the_existing_handler(self):
        # DownloadStalled must be an ordinary Exception so `except Exception` in fetch_channel handles it
        self.assertTrue(issubclass(fetch.DownloadStalled, Exception))
        self.assertFalse(issubclass(fetch.DownloadStalled, (asyncio.CancelledError, KeyboardInterrupt)))


class FinalDisconnectTest(unittest.TestCase):
    """run(): the closing disconnect is bounded and its failures never change the fetch result."""

    def _run(self, disconnect_mode):
        import os
        from unittest import mock

        events = []

        class FakeTelegramClient:
            def __init__(self, *a, **k):
                pass

            async def start(self):
                events.append("start")

            async def disconnect(self):
                events.append("disconnect")
                if disconnect_mode == "hang":
                    await asyncio.sleep(3600)
                if disconnect_mode == "raise":
                    raise RuntimeError("socket gone")

        stats = {"found": 1, "skipped_not_mvp": 0, "skipped_existing": 0, "skipped_suspended": 0,
                 "skipped_message_skiplist": 0, "skipped_download_failed": 0, "downloaded": 1}

        async def fake_fetch_channel(client, channel, conn, limit=0):
            events.append("fetch")
            return stats

        conn = mock.Mock()
        with mock.patch.dict(os.environ, {"TELEGRAM_API_ID": "1", "TELEGRAM_API_HASH": "x"}), \
                mock.patch.object(fetch, "load_dotenv"), mock.patch.object(fetch, "TelegramClient", FakeTelegramClient), \
                mock.patch.object(fetch, "get_connection", return_value=conn), mock.patch.object(fetch, "init_db"), \
                mock.patch.object(fetch, "get_latest_published_at", return_value=None), \
                mock.patch.object(fetch, "compute_scan_limit", return_value=10), \
                mock.patch.object(fetch, "fetch_channel", fake_fetch_channel), \
                mock.patch.object(fetch, "DOWNLOAD_RECONNECT_TIMEOUT_SECONDS", 0.2):
            run(fetch.run())
        return events, conn

    def test_normal_close_still_disconnects_once_after_the_fetch(self):
        events, conn = self._run("ok")
        self.assertEqual(events, ["start", "fetch", "disconnect"])
        conn.close.assert_called_once()

    def test_a_hanging_final_disconnect_is_abandoned_after_the_timeout(self):
        import time
        t = time.monotonic()
        events, conn = self._run("hang")
        self.assertEqual(events, ["start", "fetch", "disconnect"])
        self.assertLess(time.monotonic() - t, 1.5)
        conn.close.assert_called_once()  # the run still finishes normally

    def test_a_failing_final_disconnect_is_swallowed(self):
        events, conn = self._run("raise")
        self.assertEqual(events, ["start", "fetch", "disconnect"])
        conn.close.assert_called_once()

    def test_the_final_disconnect_runs_even_when_the_fetch_raises(self):
        import os
        from unittest import mock
        events = []

        class C:
            def __init__(self, *a, **k):
                pass

            async def start(self):
                pass

            async def disconnect(self):
                events.append("disconnect")

        async def boom(*a, **k):
            raise RuntimeError("fetch failed")

        with mock.patch.dict(os.environ, {"TELEGRAM_API_ID": "1", "TELEGRAM_API_HASH": "x"}), \
                mock.patch.object(fetch, "load_dotenv"), mock.patch.object(fetch, "TelegramClient", C), \
                mock.patch.object(fetch, "get_connection", return_value=mock.Mock()), mock.patch.object(fetch, "init_db"), \
                mock.patch.object(fetch, "get_latest_published_at", return_value=None), \
                mock.patch.object(fetch, "compute_scan_limit", return_value=10), \
                mock.patch.object(fetch, "fetch_channel", boom):
            with self.assertRaises(RuntimeError):
                run(fetch.run())
        self.assertEqual(events, ["disconnect"])


if __name__ == "__main__":
    unittest.main()
