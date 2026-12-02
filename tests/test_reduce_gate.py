"""The failure gate after the biweekly reduce retry (2026-11-19): a final grouping whose problem ratio is above
BIWEEKLY_REDUCE_FAIL_RATIO raises ReduceFailedError, writes nothing, keeps the failed answer in a git-ignored local file, and the
overnight wrapper counts the night as `failed` (two in a row trip the kill switch).

No API, no tracker.db, no git push: a fake model client, a temporary review_flags directory and a fake step runner."""
import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
sys.path.insert(0, str(PROJECT_ROOT / "tests"))

from src.reporting import synthesize_biweekly as sb  # noqa: E402
import biweekly_autorun as ba  # noqa: E402
from test_biweekly_reduce import FakeClient, fake_response, sections  # noqa: E402

N = 100   # sections per test: a topic holding sections 1..(N-k) leaves k missing, no duplicates, so the ratio is exactly k/N


def answer(k_missing):
    return [{"topic_label_en": "a", "section_ids": list(range(1, N - k_missing + 1))}]


class GateTestBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.flags = Path(tmp.name)
        self.logged = []
        for target, kwargs in (("REVIEW_FLAGS_DIR", {"new": self.flags}),):
            p = mock.patch.object(sb, target, **kwargs)
            p.start()
            self.addCleanup(p.stop)
        for name, value in (("count_tokens", 1234), ("record_usage", None)):
            p = mock.patch.object(sb, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(sb, "record_biweekly_reduce_run", side_effect=lambda **kw: self.logged.append(kw))
        p.start()
        self.addCleanup(p.stop)

    def reduce(self, client):
        secs = sections(N)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            return sb.run_reduce(client, [("W1", [{"topic_label_en": "a", "section_ids": list(secs)}])], secs,
                                 period=("2026-11-05", "2026-11-18"))

    def gate_file(self):
        return self.flags / "2026-11-18.biweekly_reduce_gate_failed.json"


class GateRatioTest(GateTestBase):
    def same_both_times(self, k):
        return FakeClient([fake_response(answer(k)), fake_response(answer(k))])

    def test_ratios_up_to_the_gate_pass(self):
        for k in (9, 11, 49, 50):   # 9% and 11% are the real finals on record; exactly 50% is not above the gate
            with self.subTest(ratio=k / N):
                self.logged.clear()
                topics, _, retries = self.reduce(self.same_both_times(k))
                self.assertEqual(len(topics), 1)
                self.assertEqual(self.logged[-1]["outcome"], "ok")
                self.assertFalse(self.gate_file().exists())

    def test_ratios_above_the_gate_fail_the_reduce(self):
        for k in (51, 97):
            with self.subTest(ratio=k / N):
                self.logged.clear()
                with self.assertRaises(sb.ReduceFailedError) as ctx:
                    self.reduce(self.same_both_times(k))
                self.assertIn("failure gate", str(ctx.exception))
                self.assertIn("nothing was checkpointed, written or published", str(ctx.exception))
                self.assertEqual(self.logged[-1]["outcome"], "gate_failed")
                self.assertAlmostEqual(self.logged[-1]["problem_ratio"], k / N)

    def test_the_gate_judges_the_final_ratio_not_the_first_attempt(self):
        # the real 19.11 case: first attempt 97.5% missing, the retry 10.7% -> passes, the retry is used
        topics, _, retries = self.reduce(FakeClient([fake_response(answer(97)), fake_response(answer(11))]))
        self.assertEqual(retries, 1)
        self.assertEqual(self.logged[-1]["outcome"], "ok")
        self.assertEqual(self.logged[-1]["retry_used"], 1)

    def test_a_retry_that_is_also_catastrophic_fails(self):
        with self.assertRaises(sb.ReduceFailedError):
            self.reduce(FakeClient([fake_response(answer(97)), fake_response(answer(90))]))   # best of two is still 90%
        self.assertEqual(self.logged[-1]["retry_used"], 1)

    def test_a_good_first_attempt_is_not_retried_or_gated(self):
        client = FakeClient([fake_response(answer(3))])
        self.reduce(client)
        self.assertEqual(len(client.calls), 1)


class GateSavedAnswerTest(GateTestBase):
    def test_the_failed_grouping_is_saved_locally(self):
        with self.assertRaises(sb.ReduceFailedError) as ctx:
            self.reduce(FakeClient([fake_response(answer(97)), fake_response(answer(95))]))
        self.assertIn("review_flags/2026-11-18.biweekly_reduce_gate_failed.json", str(ctx.exception))
        data = json.loads(self.gate_file().read_text(encoding="utf-8"))
        self.assertAlmostEqual(data["final_problem_ratio"], 0.95)
        self.assertAlmostEqual(data["first_attempt_problem_ratio"], 0.97)
        self.assertEqual((data["fail_gate"], data["retried"]), (0.5, True))
        self.assertEqual(len(data["missing_section_ids"]), 95)
        self.assertEqual(data["topics"], answer(95))

    def test_a_save_failure_does_not_hide_the_gate_failure(self):
        with mock.patch.object(Path, "write_text", side_effect=OSError("disk full")):
            with self.assertRaises(sb.ReduceFailedError) as ctx:
                self.reduce(FakeClient([fake_response(answer(97)), fake_response(answer(97))]))
        self.assertIn("failure gate", str(ctx.exception))
        self.assertNotIn("the answer was saved", str(ctx.exception))

    def test_the_file_is_ignored_by_git(self):
        if shutil.which("git") is None:
            self.skipTest("git not available")
        r = subprocess.run(["git", "check-ignore", "-q", "data/processed/review_flags/2026-11-18.biweekly_reduce_gate_failed.json"],
                           cwd=PROJECT_ROOT)
        self.assertEqual(r.returncode, 0)


class GateOutsideTheReduceTest(unittest.TestCase):
    def test_a_gate_failure_exits_with_the_reduce_failed_code_and_writes_nothing(self):
        # the existing wiring: run_stage1 raising ReduceFailedError (which is what the gate raises) -> EXIT_REDUCE_FAILED, and main
        # returns before anything is written to the DB (the writes come after run_stage1)
        from test_biweekly_reduce import MainExitCodeTest
        case = MainExitCodeTest("test_reduce_failure_exits_with_its_own_code")
        code = case.run_main(run_stage1=mock.Mock(side_effect=sb.ReduceFailedError("final grouping is unusable")))
        self.assertEqual(code, sb.EXIT_REDUCE_FAILED)


class GateBreakerTest(unittest.TestCase):
    """The wrapper side: exit code 3 is a failed step, a failed step is a `failed` night, two in a row trip the breaker."""

    def night(self, d, as_of):
        steps = []

        def run_step(log, name, args, timeout_key=None):
            steps.append(name)
            ok = name != "synthesize_biweekly"   # synthesize exits 3 = EXIT_REDUCE_FAILED
            return ba.autorun.StepResult(name, ok, 0 if ok else sb.EXIT_REDUCE_FAILED, "", "")

        git, emails, disabled = mock.Mock(return_value=(True, "ok")), [], []
        with mock.patch.object(sys, "argv", ["biweekly_autorun", "--as-of", as_of]), \
                mock.patch.object(ba, "STATE_FILE", d / "state.json"), \
                mock.patch.object(ba, "KILLSWITCH_FLAG", d / "kill.flag"), \
                mock.patch.object(ba, "PAUSE_NEXT_FLAG", d / "pause.flag"), \
                mock.patch.object(ba.autorun, "LOG_DIR", d), \
                mock.patch.object(ba.autorun, "load_env"), \
                mock.patch.object(ba.autorun, "run_step", run_step), \
                mock.patch.object(ba.autorun, "do_git_sequence", git), \
                mock.patch.object(ba.autorun, "send_email", lambda s, b: emails.append(s)), \
                mock.patch.object(ba, "disable_scheduled_task", lambda log: disabled.append(True)), \
                mock.patch.object(ba, "get_connection", return_value=mock.MagicMock()), \
                mock.patch.object(ba, "missing_days_problem", return_value=None), \
                mock.patch.object(ba, "notify_started", return_value=True), \
                mock.patch.object(ba, "biweekly_period_exists", return_value=False):
            code = ba.main()
        return code, steps, git, emails, disabled

    def test_one_gate_failure_is_a_failed_night_without_publish_or_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            code, steps, git, emails, disabled = self.night(d, "2026-11-26")
            state = json.loads((d / "state.json").read_text(encoding="utf-8"))
            self.assertEqual((code, steps), (1, ["synthesize_biweekly"]))
            self.assertEqual((state["last_outcome"], state["consecutive_failures"]), ("failed", 1))
            git.assert_not_called()
            self.assertFalse((d / "kill.flag").exists())
            self.assertEqual(disabled, [])
            self.assertTrue(any("FAILED" in s for s in emails))

    def test_two_gate_failures_in_a_row_trip_the_kill_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            self.night(d, "2026-11-26")
            code, steps, git, emails, disabled = self.night(d, "2026-12-03")
            state = json.loads((d / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["consecutive_failures"], ba.CONSECUTIVE_FAILURE_LIMIT)
            self.assertTrue((d / "kill.flag").exists())
            self.assertEqual(disabled, [True])
            self.assertTrue(any("PAUSED" in s for s in emails))
            git.assert_not_called()


if __name__ == "__main__":
    unittest.main()
