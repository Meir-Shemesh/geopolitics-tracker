"""publish.py timing log (_tick): measurement only. It never raises, never changes what publish does, and the summary line lists
every sub-step in order."""
import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

from src.publishing import publish


class PublishTimingTest(unittest.TestCase):
    def setUp(self):
        publish._TIMINGS.clear()
        publish._TICK[0] = 0.0

    def test_ticks_record_each_label_in_order_and_print_nothing(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            for label in ("start", "load reports", "build_manifest"):
                publish._tick(label)
        self.assertEqual([l for l, _ in publish._TIMINGS], ["start", "load reports", "build_manifest"])
        self.assertTrue(all(s >= 0 for _, s in publish._TIMINGS))
        self.assertEqual(buf.getvalue(), "")  # the only log line added is the final summary

    def test_the_summary_is_exactly_one_line_and_lists_the_steps(self):
        for label in ("start", "load reports", "build_manifest"):
            publish._tick(label)
        buf = io.StringIO()
        with redirect_stdout(buf):
            publish._print_timing_summary()
        out = buf.getvalue()
        self.assertEqual(out.count("\n"), 1)
        self.assertTrue(out.startswith("PUBLISH TIMING: load reports="))
        self.assertIn("build_manifest=", out)
        self.assertIn("| total=", out)

    def test_a_failure_while_printing_the_summary_is_swallowed(self):
        publish._TIMINGS.append(("bad", "not a number"))
        with redirect_stdout(io.StringIO()):
            publish._print_timing_summary()  # must not raise

    def test_a_failure_inside_the_timer_is_swallowed(self):
        with mock.patch.object(publish.time, "monotonic", side_effect=RuntimeError("clock broke")):
            publish._tick("anything")  # must not raise
        self.assertEqual(publish._TIMINGS, [])


if __name__ == "__main__":
    unittest.main()
