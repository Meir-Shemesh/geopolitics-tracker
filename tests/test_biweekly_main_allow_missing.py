"""main()-level check of biweekly_allow_missing_days: the whole night run with the steps mocked.

Window 2026-11-26..2026-12-09 (the run of 2026-12-10 01:30). Config value 1 with one missing daily
report (6.12) proceeds and passes --allow-missing-days to synthesize_biweekly; three missing days stop
the run before any step, whatever the allowance (the cap is 2)."""
import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import biweekly_autorun as ba  # noqa: E402

WINDOW = (date(2026, 11, 26), date(2026, 12, 9))


def ok_result(name):
    return ba.autorun.StepResult(name, True, 0, "", "")


class MainAllowMissingTest(unittest.TestCase):
    def run_main(self, config_value, missing, *, period_row=True):
        """Runs ba.main() for 2026-12-10; returns (exit_code, steps_run, state, emails, git_calls)."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        config = tmp / "config.json"
        config.write_text(json.dumps({} if config_value is None else {"biweekly_allow_missing_days": config_value}))
        state_file = tmp / "biweekly_state.json"
        steps, emails, git_calls = [], [], []

        def fake_run_step(log, name, args, *a, **kw):
            steps.append((name, list(args)))
            return ok_result(name)

        def fake_git(log, today, paths=None, commit_message=None):
            git_calls.append(paths)
            return True, "committed and pushed"

        patches = [
            mock.patch.object(sys, "argv", ["biweekly_autorun.py", "--as-of", "2026-12-10"]),
            mock.patch.object(ba.autorun, "load_env"),
            mock.patch.object(ba.autorun, "LOG_DIR", tmp / "logs"),
            mock.patch.object(ba.autorun, "CONFIG_FILE", config),
            mock.patch.object(ba, "STATE_FILE", state_file),
            mock.patch.object(ba, "KILLSWITCH_FLAG", tmp / "biweekly_killswitch.flag"),
            mock.patch.object(ba, "PAUSE_NEXT_FLAG", tmp / "biweekly_pause_next.flag"),
            mock.patch.object(ba, "get_connection", return_value=mock.MagicMock()),
            mock.patch.object(ba, "select_due", return_value=WINDOW),
            mock.patch.object(ba, "get_report_dates_in_range", return_value=set()),
            mock.patch.object(ba, "missing_published_days", return_value=list(missing)),
            mock.patch.object(ba, "biweekly_period_exists", return_value=period_row),
            mock.patch.object(ba, "notify_started"),
            mock.patch.object(ba, "disable_scheduled_task"),
            mock.patch.object(ba.autorun, "run_step", side_effect=fake_run_step),
            mock.patch.object(ba.autorun, "do_git_sequence", side_effect=fake_git),
            mock.patch.object(ba.autorun, "send_email", side_effect=lambda s, b: emails.append((s, b))),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        code = ba.main()
        state = json.loads(state_file.read_text()) if state_file.exists() else None
        return code, steps, state, emails, git_calls

    def test_one_missing_day_with_allowance_one_runs_with_flag(self):
        code, steps, state, emails, git_calls = self.run_main(1, ["2026-12-06"])
        self.assertEqual(code, 0)
        self.assertEqual([n for n, _ in steps], ["synthesize_biweekly", "publish"])
        synth_args = steps[0][1]
        self.assertIn("--allow-missing-days", synth_args)
        self.assertNotIn("--force", synth_args)
        self.assertEqual(synth_args[synth_args.index("--start") + 1], "2026-11-26")
        self.assertEqual(synth_args[synth_args.index("--end") + 1], "2026-12-09")
        self.assertEqual(git_calls, [ba.GIT_PATHS])
        self.assertEqual(state["last_outcome"], "published")
        self.assertEqual(state["consecutive_failures"], 0)
        self.assertIn("published", emails[-1][0])

    def test_three_missing_days_stop_before_any_step(self):
        three = ["2026-12-04", "2026-12-05", "2026-12-06"]
        for allowance in (1, 2, 9):  # 9 is capped at 2 - still not enough
            with self.subTest(allowance=allowance):
                code, steps, state, emails, git_calls = self.run_main(allowance, three)
                self.assertEqual(code, 1)
                self.assertEqual(steps, [])
                self.assertEqual(git_calls, [])
                self.assertEqual(state["last_outcome"], "failed")
                self.assertIn("3 of 14", state["last_detail"])
                self.assertIn("NOT produced", emails[-1][0])

    def test_one_missing_day_without_allowance_stops(self):
        for value in (None, 0):
            with self.subTest(config=value):
                code, steps, state, emails, git_calls = self.run_main(value, ["2026-12-06"])
                self.assertEqual(code, 1)
                self.assertEqual(steps, [])
                self.assertEqual(state["last_outcome"], "failed")

    def test_complete_period_never_passes_the_flag(self):
        code, steps, state, emails, git_calls = self.run_main(1, [])
        self.assertEqual(code, 0)
        self.assertNotIn("--allow-missing-days", steps[0][1])


if __name__ == "__main__":
    unittest.main()
