"""prevent_system_sleep(): requests ES_CONTINUOUS|ES_SYSTEM_REQUIRED, releases with ES_CONTINUOUS, never raises."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))
import daily_autorun  # noqa: E402


@unittest.skipUnless(os.name == "nt", "Windows only")
class KeepAwakeTests(unittest.TestCase):
    def test_request_then_release(self):
        with mock.patch.object(daily_autorun, "_set_execution_state") as fake:
            release = daily_autorun.prevent_system_sleep()
            release()
        self.assertEqual([c.args[0] for c in fake.call_args_list],
                         [daily_autorun.ES_CONTINUOUS | daily_autorun.ES_SYSTEM_REQUIRED, daily_autorun.ES_CONTINUOUS])

    def test_failure_does_not_raise(self):
        logs = []
        with mock.patch.object(daily_autorun, "_set_execution_state", side_effect=OSError("boom")):
            release = daily_autorun.prevent_system_sleep(logs.append)
            release()
        self.assertTrue(any("continuing without it" in m for m in logs))


if __name__ == "__main__":
    unittest.main()
