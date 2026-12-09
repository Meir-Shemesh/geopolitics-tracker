"""biweekly_allow_missing_days: how many missing daily reports the overnight run tolerates."""
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import biweekly_autorun as ba  # noqa: E402

PERIOD = (date(2026, 11, 26), date(2026, 12, 9))


class AllowedMissingDaysTest(unittest.TestCase):
    def _allowed(self, config):
        with mock.patch.object(ba.autorun, "load_json", return_value=config):
            return ba.allowed_missing_days()

    def test_default_is_strict(self):
        self.assertEqual(self._allowed({}), 0)

    def test_value_is_used_and_capped_at_two(self):
        self.assertEqual(self._allowed({"biweekly_allow_missing_days": 1}), 1)
        self.assertEqual(self._allowed({"biweekly_allow_missing_days": 2}), 2)
        self.assertEqual(self._allowed({"biweekly_allow_missing_days": 9}), 2)

    def test_garbage_and_negative_mean_zero(self):
        self.assertEqual(self._allowed({"biweekly_allow_missing_days": "x"}), 0)
        self.assertEqual(self._allowed({"biweekly_allow_missing_days": -3}), 0)


class ToleratedTest(unittest.TestCase):
    def _tolerated(self, missing, allow):
        with mock.patch.object(ba, "get_report_dates_in_range", return_value=set()), \
                mock.patch.object(ba, "missing_published_days", return_value=missing):
            return ba.tolerated_missing_days(object(), PERIOD, allow)

    def test_within_allowance(self):
        self.assertEqual(self._tolerated(["2026-12-06"], 2), ["2026-12-06"])
        self.assertEqual(self._tolerated(["2026-12-06", "2026-12-07"], 2), ["2026-12-06", "2026-12-07"])

    def test_over_allowance_or_zero_allowance_refuses(self):
        self.assertEqual(self._tolerated(["a", "b", "c"], 2), [])
        self.assertEqual(self._tolerated(["2026-12-06"], 0), [])
        self.assertEqual(self._tolerated([], 2), [])


if __name__ == "__main__":
    unittest.main()
