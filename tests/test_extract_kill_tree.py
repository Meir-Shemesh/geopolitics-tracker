"""2026-12-23: the extract step timed out at 5400 s, but only the parent was killed; the per-file child (FAZ) kept running and
committed to the DB 17 minutes after the wrapper had declared the day failed. The extract step must kill the whole process tree."""
import inspect
import re
import unittest

from scripts import daily_autorun


class ExtractKillsTreeTest(unittest.TestCase):
    def test_extract_step_is_run_with_kill_tree(self):
        source = inspect.getsource(daily_autorun)
        match = re.search(r'run_step\(log, "extract", \["src\.extraction\.extract"\](?P<rest>[^)]*)\)', source)
        self.assertIsNotNone(match, "the extract step call was not found")
        self.assertIn("kill_tree=True", match.group("rest"))


if __name__ == "__main__":
    unittest.main()
