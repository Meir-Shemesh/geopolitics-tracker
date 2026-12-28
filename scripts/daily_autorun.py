"""Fully autonomous daily pipeline run, meant to be fired by a scheduled task
(Windows Task Scheduler) once a day with nobody watching - e.g. while the
project owner is away for several days. This is a deterministic *wrapper*
around the existing pipeline scripts (subprocess calls, checked by exit code/
timeout, never by inspecting output text and "judging" it) - it does not
re-implement or second-guess any pipeline logic itself.

Sequence (mirrors exactly what was run by hand this past week, see
PROJECT_LOG for 2026-09-27/28's manual autonomous runs):

    unittest (sanity gate) -> fetch -> pdf_health_check -> extract
    -> screen (per-file, excluding anything pdf_health_check flagged SUSPECT)
    -> analyze -> synthesize (one retry on failure) -> orphan_review (report-only)
    -> render -> publish -> git add/commit/push

    The biweekly trends report is NOT part of this run any more (moved out
    2026-10-12): it has its own scheduled task and wrapper,
    scripts/biweekly_autorun.py, firing overnight after the period's closing
    Wednesday so the report is ready Thursday morning. All this run still does
    about it is a read-only check - if a period closed at least a day ago and
    has no row in tracker.db, the daily summary email says so (see
    missing_biweekly_period_warning). That check lives here, in a separate
    process and a separate scheduled task from the overnight run, so it also
    catches the night the machine was simply off.

Failure policy (see CLAUDE.md-style reasoning in comments below):
  - A single source failing inside fetch/screen/analyze (a bad download, a
    SUSPECT file) is NOT a wrapper-level failure - that's already handled
    inside those scripts / by the per-file screening exclusion below. The
    wrapper only reacts to a *step itself* exiting non-zero or timing out.
  - synthesize.py gets exactly one retry (Stage-1 topic clustering is the
    single most fragile point in the whole pipeline per CLAUDE.md's own
    architecture notes) - if the second attempt also fails, the wrapper
    aborts the day entirely: no render, no publish, no commit. Every other
    step gets zero retries - same "don't push partial state" policy, just
    without the extra retry step.py.py.
  - The biweekly-period check is informational only and can never fail the
    day - any error inside it is swallowed and reported as "check failed".
  - Two consecutive failed days trips the kill-switch: the scheduled task
    disables itself (both a state-file flag AND the actual Windows task, so
    a stray manual re-trigger can't silently resume without notice) and an
    emergency email goes out. Nothing more happens until a human clears
    automation_state/killswitch.flag by hand.

State lives under automation_state/ (see .gitignore - never committed) and
in .pause_automation at the project root - both intentionally simple flat
files a human can inspect or edit by hand without any tooling.
"""
import json
import os
import shutil
import smtplib
import subprocess
import sys
import time
from datetime import date, datetime
from email.mime.text import MIMEText
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
from src.common import biweekly  # noqa: E402
from src.common.biweekly import PERIOD_LENGTH_DAYS, expected_rolling_window, latest_closed_period  # noqa: E402
VENV_PYTHON = PROJECT_ROOT / "venv" / "Scripts" / "python.exe"

STATE_DIR = PROJECT_ROOT / "automation_state"
LOG_DIR = STATE_DIR / "logs"
STATE_FILE = STATE_DIR / "state.json"
CONFIG_FILE = STATE_DIR / "config.json"
KILLSWITCH_FLAG = STATE_DIR / "killswitch.flag"
PAUSE_FLAG = PROJECT_ROOT / ".pause_automation"

SCHEDULED_TASK_NAME = "GeopoliticsTrackerDailyAutorun"

CONSECUTIVE_FAILURE_LIMIT = 2  # trips the kill-switch after this many failed days in a row
UNITTEST_ATTEMPTS = 2  # the sanity gate runs the unchanged suite once more before the day is declared failed

# Generous per-step ceilings - not tuned to the typical case, tuned to catch a
# genuine hang (an actual WeasyPrint render.py hang was observed and manually
# killed this same week, taking ~1 hour on a date that normally renders in
# under a minute - a step that slow is never going to finish usefully inside
# an unattended run, so cutting it off and retrying tomorrow beats sitting on
# it for the rest of the vacation).
TIMEOUTS = {
    # Raised 5 -> 10 min on 2026-11-18: the 15:00 run on 18.11 hit the old ceiling (suite normally 37-71 s) while the disk
    # was saturated (sampler: avg 310% busy, queue 3.2, vs <=56% on the 6 days before); the same suite passed in 37-45 s
    # right after. A real hang still costs only 2 x 10 min (see UNITTEST_ATTEMPTS).
    # Raised 10 -> 20 min on 2026-12-09: on 8.12 the suite ran 452 s at 21:15 (usual 40-250 s) with OneDrive and the
    # antivirus busy right after a wake; a throttled laptop (Modern Standby) made it 9,270 s. 20 min keeps a real hang
    # at 2 x 20 min while giving a slow-but-healthy machine room; it does NOT make a sleeping machine safe (see
    # prevent_system_sleep()).
    "unittest": 20 * 60,
    # Raised 90 -> 120 min on 2026-11-07 (PROJECT_LOG 4.130): fetch took 39-57 min on recent days; a heavy weekend
    # day should not sit within a few minutes of the old ceiling.
    "fetch": 120 * 60,
    "pdf_health_check": 10 * 60,
    # Raised 45 -> 90 min on 2026-11-07 (PROJECT_LOG 4.130): The Guardian UK alone took 27 min and the Telegraph 8 min, the
    # run hit 45 min with 2 of 10 files left. Each file also has its own 40 min ceiling inside extract.py.
    "extract": 90 * 60,
    # Raised from 20 min to 50 min on 2026-10-10 (see PROJECT_LOG) after a real
    # timeout: measured steady throughput is ~1.7s/page with no stalls, so even
    # a single ordinary day's extraction (714 pages that day) already brushes
    # the old 1200s ceiling - before any backlog/duplicate pages add to the
    # queue. 3000s covers a normal day plus a real backlog with headroom.
    # Raised 50 -> 90 min on 2026-10-31: 851 pages ran at 4.8 s/page (API slowdown, normally ~2 s)
    # and timed out at 624 pages; the same day's rerun finished the rest at the normal rate.
    "screen": 90 * 60,
    # Raised 60 -> 90 min on 2026-11-07 (PROJECT_LOG 4.129) with the analyze batch: the worst case is the whole
    # 20 min batch wait (ANALYZE_BATCH_TIMEOUT_SECONDS) + up to 2 min to cancel it + every page again by regular calls
    # (26 min for the 495 pages of 6.11, 36-40 min for the ~1,000-page days of 24.10/30.10) = 48-62 min.
    "analyze": 90 * 60,
    # Raised 20 -> 30 min on 2026-11-06 (PROJECT_LOG 4.128): the 449-article day of 6.11 took 12.0 min (60% of the old
    # ceiling; ~136 stage-2 calls). A day near the stage-1 output ceiling (about 600-750 articles) would run past 20 min.
    # Raised 30 -> 45 min on 2026-11-10 (PROJECT_LOG 4.136) with SYNTH_USE_BATCH: the worst case is stage 1 (up to 5 min) +
    # a batch wait of 12 min + cancel (up to 2) + a full regular stage 2 (7-15 min) = about 34 min.
    "synthesize": 45 * 60,
    "orphan_review": 5 * 60,
    # OCR stage (src/extraction/ocr.py, only when automation_state/config.json has "ocr_stage": true): the stage keeps its own
    # 45 min budget; this ceiling is only the backstop for a hung process. Never fatal for the day.
    "ocr": 50 * 60,
    # Raised 15 -> 25 min on 2026-10-13 and 25 -> 60 min on 2026-10-16 (PROJECT_LOG
    # 4.101): render time scales with the number of sections (PDF generation is
    # ~12 min per language at 137 sections). 16.10 (137 sections, the largest day
    # so far) was cut at 25 min with the German PDF still missing.
    # Raised 60 -> 120 min on 2026-10-30: 158 sections (466 articles) needed ~24 min per
    # PDF language and the run was cut at 60 min with the German PDF unfinished.
    "render": 120 * 60,
    # Used by scripts/biweekly_autorun.py (which shares run_step), not by this
    # script's own sequence. The map-reduce (Stage 1) + per-topic narrative
    # writing (Stage 2) for a full 14-day period - a few minutes for the
    # P1/P2/P3 dry-runs (see PROJECT_LOG); the ceiling is generous because no
    # live period has been timed yet and nobody is watching at 01:30. No
    # separate "render_biweekly" step exists - publish.py builds every
    # biweekly_periods row's pages on every run, same as for daily reports.
    "synthesize_biweekly": 40 * 60,
    # Raised 10 -> 40 min on 2026-12-15: the 15:00 run on 15.12 hit the old ceiling while the machine was loaded (the Hebrew PDF
    # render took 107 s instead of ~11 s); publish takes ~3 min on a quiet machine, ~10 min on 14.12. Shared with
    # scripts/biweekly_autorun.py (same run_step / TIMEOUTS lookup by step name).
    "publish": 40 * 60,
    "git": 5 * 60,
}

# The fetch ceiling can be overridden without a code change (added 2026-11-21 after the 15:00 run hit 7,200 s with the Telegram
# downloads 3-15x slower than on the day before): first the environment variable, then fetch_timeout_seconds in
# automation_state/config.json, otherwise TIMEOUTS["fetch"] above. An invalid value is ignored (with a log line), a valid one
# outside the limits is clamped to them (with a log line).
FETCH_TIMEOUT_DEFAULT_SECONDS = TIMEOUTS["fetch"]   # captured here so a later override of TIMEOUTS["fetch"] cannot change the default
FETCH_TIMEOUT_ENV = "GEO_FETCH_TIMEOUT_SECONDS"
FETCH_TIMEOUT_CONFIG_KEY = "fetch_timeout_seconds"
FETCH_TIMEOUT_MIN_SECONDS = 600
FETCH_TIMEOUT_MAX_SECONDS = 28_800


def _parse_fetch_timeout(raw) -> tuple[int | None, str | None]:
    """(seconds, None) for a usable number, (None, reason) when it must be ignored. Not a number, empty, negative, zero, NaN
    and infinity are all ignored; a bool is not a number here."""
    if raw is None:
        return None, None
    if isinstance(raw, bool):
        return None, "not a number"
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return None, "empty"
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None, "not a number"
    if value != value or value in (float("inf"), float("-inf")):
        return None, "not a finite number"
    if value <= 0:
        return None, "not positive"
    return int(value), None


def resolve_fetch_timeout(env_value=None, config_value=None) -> tuple[int, str, list[str]]:
    """(seconds, source, notes): the effective fetch ceiling, where it came from ("env GEO_FETCH_TIMEOUT_SECONDS",
    "config.json fetch_timeout_seconds" or "default") and the log lines about ignored or clamped values. Pure."""
    notes: list[str] = []
    for label, raw in ((f"env {FETCH_TIMEOUT_ENV}", env_value), (f"config.json {FETCH_TIMEOUT_CONFIG_KEY}", config_value)):
        seconds, problem = _parse_fetch_timeout(raw)
        if problem:
            notes.append(f"fetch timeout: ignoring {label}={raw!r} ({problem}).")
        if seconds is None:
            continue
        clamped = min(max(seconds, FETCH_TIMEOUT_MIN_SECONDS), FETCH_TIMEOUT_MAX_SECONDS)
        if clamped != seconds:
            notes.append(f"fetch timeout: {label}={seconds}s is outside {FETCH_TIMEOUT_MIN_SECONDS}-{FETCH_TIMEOUT_MAX_SECONDS}s, "
                         f"clamped to {clamped}s.")
        return clamped, label, notes
    return FETCH_TIMEOUT_DEFAULT_SECONDS, "default", notes


def log_open(today: str):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / f"{today}.log"
    fh = open(path, "a", encoding="utf-8")

    def _log(msg: str) -> None:
        line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
        print(line)
        fh.write(line + "\n")
        fh.flush()

    return _log, fh, path


def load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return dict(default)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return dict(default)


def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


class StepResult:
    def __init__(self, name: str, ok: bool, returncode: int | None, stdout: str, stderr: str, note: str = ""):
        self.name = name
        self.ok = ok
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.note = note


def kill_process_tree(pid: int) -> None:
    """Kills `pid` and every process it started (Windows: taskkill /T /F). subprocess's own timeout handling only kills the
    direct child, so a suite that hangs inside a test's subprocess would leave that subprocess (and the files it holds)
    alive into the next attempt. Never raises."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            os.kill(pid, 9)
    except Exception:  # noqa: BLE001 - best effort; the caller kills the direct child as well
        pass


def run_step(log, name: str, args: list[str], timeout_key: str | None = None, kill_tree: bool = False) -> StepResult:
    """Runs one `venv-python -m <module> <args>` step. Success is defined
    ONLY by exit code (0) - never by inspecting stdout text - per the
    deterministic-wrapper brief. `timeout_key` looks up TIMEOUTS; falls back
    to `name` itself if not given."""
    timeout = TIMEOUTS.get(timeout_key or name, 30 * 60)
    cmd = [str(VENV_PYTHON), "-m", *args]
    log(f"START {name}: {' '.join(cmd)} (timeout {timeout}s)")
    try:
        if kill_tree:
            # Same capture and timeout as subprocess.run below, but with the process handle kept so a timeout can kill the
            # WHOLE tree (not only the direct child) before the caller starts another attempt.
            popen = subprocess.Popen(cmd, cwd=str(PROJECT_ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                     encoding="utf-8", errors="replace")
            try:
                out, err = popen.communicate(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                kill_process_tree(popen.pid)
                popen.kill()
                out, err = popen.communicate()
                raise subprocess.TimeoutExpired(cmd, timeout, output=out, stderr=err) from exc
            proc = subprocess.CompletedProcess(cmd, popen.returncode, out, err)
        else:
            proc = subprocess.run(
                cmd, cwd=str(PROJECT_ROOT), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout,
            )
    except subprocess.TimeoutExpired as e:
        log(f"TIMEOUT {name} after {timeout}s" + (" (process tree killed)" if kill_tree else ""))
        # subprocess.run() already captured whatever reached the pipes before the kill -
        # log it exactly like the success path does, or a timeout leaves no trace of how
        # far the step actually got (see PROJECT_LOG 2026-10-10: a screen.py timeout looked
        # like a silent hang in the log, when the DB showed steady, un-stuck progress the
        # whole time - this tail was sitting in e.stdout, just never printed).
        if e.stdout:
            log(f"  --- {name} stdout (tail, before timeout) ---\n" + "\n".join(e.stdout.splitlines()[-40:]))
        if e.stderr:
            log(f"  --- {name} stderr (tail, before timeout) ---\n" + "\n".join(e.stderr.splitlines()[-40:]))
        return StepResult(name, False, None, e.stdout or "", e.stderr or "", note=f"timed out after {timeout}s")
    ok = proc.returncode == 0
    log(f"{'OK' if ok else 'FAIL'} {name} (exit {proc.returncode})")
    if proc.stdout:
        log(f"  --- {name} stdout (tail) ---\n" + "\n".join(proc.stdout.splitlines()[-40:]))
    if not ok and proc.stderr:
        log(f"  --- {name} stderr (tail) ---\n" + "\n".join(proc.stderr.splitlines()[-40:]))
    if ok and name == "unittest":
        # unittest runs with -b (passing tests' prints are dropped); keep only the result lines ("Ran N tests", "OK").
        summary = [line for line in proc.stderr.splitlines() if line.startswith(("Ran ", "OK", "FAILED"))]
        log("  unittest: " + " | ".join(summary))
    return StepResult(name, ok, proc.returncode, proc.stdout, proc.stderr)


def run_unittest_gate(log, runner=None) -> StepResult:
    """The sanity gate: the full, unchanged suite, at most UNITTEST_ATTEMPTS times. A failure or timeout of the first
    attempt is logged in full (run_step already prints its output) and the suite is run once more before the day is
    declared failed; the duration of every attempt is logged. No test is changed or skipped here - a suite that fails
    on both attempts still fails the day. `runner` exists for the tests."""
    runner = runner or run_step
    first_failure = None
    result = None
    for attempt in range(1, UNITTEST_ATTEMPTS + 1):
        started = time.monotonic()
        result = runner(log, "unittest", ["unittest", "discover", "-b", "-s", "tests"], timeout_key="unittest",
                        kill_tree=True)
        log(f"  unittest attempt {attempt}/{UNITTEST_ATTEMPTS}: {'OK' if result.ok else 'FAILED'} "
            f"in {time.monotonic() - started:.1f}s")
        if result.ok:
            if first_failure is not None:
                result.note = f"passed on attempt {attempt}; attempt 1 failed ({first_failure.note or 'exit ' + str(first_failure.returncode)})"
                log(f"  unittest: {result.note}")
            return result
        first_failure = first_failure or result
        if attempt < UNITTEST_ATTEMPTS:
            log(f"  unittest attempt {attempt} failed ({result.note or 'exit ' + str(result.returncode)}); running the suite once more")
    result.note = f"failed on all {UNITTEST_ATTEMPTS} attempts" + (f" ({result.note})" if result.note else "")
    return result


def run_git(log, args: list[str]) -> StepResult:
    cmd = ["git", *args]
    log(f"START git {' '.join(args)}")
    try:
        proc = subprocess.run(
            cmd, cwd=str(PROJECT_ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=TIMEOUTS["git"],
        )
    except subprocess.TimeoutExpired as e:
        log(f"TIMEOUT git {' '.join(args)}")
        return StepResult("git", False, None, e.stdout or "", e.stderr or "", note="timed out")
    ok = proc.returncode == 0
    log(f"{'OK' if ok else 'FAIL'} git {' '.join(args)} (exit {proc.returncode})\n{proc.stdout}\n{proc.stderr}")
    return StepResult("git", ok, proc.returncode, proc.stdout, proc.stderr)


def do_git_sequence(
    log, today: str, paths: list[str] | None = None, commit_message: str | None = None,
) -> tuple[bool, str]:
    """`paths` narrows staging to those paths (`git add -- <paths>`) instead of
    the default `git add -A`; `commit_message` replaces the daily message.
    Both exist for scripts/biweekly_autorun.py - the defaults are this
    script's own unchanged behaviour.

    Returns (ok, note). 'nothing to commit' is a normal, successful
    outcome (not every day necessarily changes tracked output), never a
    failure. A remote that has moved on (fetch shows we're behind) is
    deliberately NOT auto-merged/rebased here - that's judged too risky for
    an unattended run; it's surfaced as a failure so a human resolves it by
    hand, exactly like every other "don't push partial/uncertain state"
    case."""
    add = run_git(log, ["add", "-A"] if paths is None else ["add", "--", *paths])
    if not add.ok:
        return False, "git add failed"

    diff = subprocess.run(
        ["git", "diff", "--cached", "--quiet"], cwd=str(PROJECT_ROOT), timeout=TIMEOUTS["git"],
    )
    if diff.returncode == 0:
        log("git: nothing staged - nothing to commit today")
        return True, "nothing to commit"

    msg_path = STATE_DIR / "commit_msg.txt"
    msg_path.write_text(
        commit_message or (
            f"Daily automated report for {today}\n\n"
            f"Autonomous run via scripts/daily_autorun.py - see automation_state/logs/{today}.log "
            f"for the full step-by-step record.\n\n"
            f"Co-Authored-By: Claude Sonnet 5 <noreply@anthropic.com>\n"
        ),
        encoding="utf-8",
    )
    commit = run_git(log, ["commit", "-F", str(msg_path)])
    if not commit.ok:
        return False, "git commit failed"

    fetch = run_git(log, ["fetch", "origin"])
    if not fetch.ok:
        return False, "git fetch failed"
    status = subprocess.run(
        ["git", "status", "-sb"], cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=TIMEOUTS["git"],
    )
    if "behind" in status.stdout:
        log(f"git: local branch is behind origin/main - not auto-merging. status: {status.stdout.strip()}")
        return False, "local branch behind origin/main - needs a human to reconcile"

    push = run_git(log, ["push", "origin", "main"])
    if not push.ok:
        return False, "git push failed"
    return True, "committed and pushed"


def send_email(subject: str, body: str) -> None:
    address = os.environ.get("AUTOMATION_GMAIL_ADDRESS")
    app_password = os.environ.get("AUTOMATION_GMAIL_APP_PASSWORD")
    to_address = os.environ.get("AUTOMATION_ALERT_TO", address or "")
    if not address or not app_password or not to_address:
        print("EMAIL NOT SENT (missing AUTOMATION_GMAIL_ADDRESS/AUTOMATION_GMAIL_APP_PASSWORD/"
              "AUTOMATION_ALERT_TO in .env) - printing body instead:\n")
        print(f"Subject: {subject}\n\n{body}")
        return
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = address
    msg["To"] = to_address
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=60) as server:
        server.starttls()
        server.login(address, app_password)
        server.sendmail(address, [to_address], msg.as_string())


def send_email_safely(log, subject: str, body: str) -> bool:
    """send_email() for main(): a failure to send (SMTP down, bad credentials, no network - e.g. the machine just
    woke from standby) is logged and swallowed, so it can neither crash the wrapper before its remaining cleanup
    (state, final log line, exit code) nor hide the real outcome of the run. Returns True if the send did not raise."""
    try:
        send_email(subject, body)
        return True
    except Exception as e:
        log(f"EMAIL SEND FAILED ({e!r}) for subject {subject!r} - continuing; the outcome is in this log and state.json.")
        return False


def disable_scheduled_task(log) -> None:
    """Best-effort - a permissions failure here must never itself crash the
    wrapper (the killswitch.flag file is the real, always-effective stop;
    disabling the Task Scheduler entry too is belt-and-suspenders)."""
    try:
        subprocess.run(
            ["schtasks", "/Change", "/TN", SCHEDULED_TASK_NAME, "/Disable"],
            capture_output=True, text=True, timeout=30,
        )
        log(f"Disabled scheduled task '{SCHEDULED_TASK_NAME}' via schtasks.")
    except Exception as e:
        log(f"Could not disable scheduled task automatically ({e!r}) - killswitch.flag still stops future runs.")


def missing_biweekly_period_warning(today: date) -> str:
    """One line for the daily summary email. Read-only - never synthesizes
    anything itself. Only looks one period back: once the next one closes,
    an old gap stops being this run's news (publish.py's hub simply lists
    whatever periods exist)."""
    try:
        if biweekly.ROLLING_WINDOW_ENABLED:
            # Rolling mode: every Thursday's overnight run should have produced the window ending the
            # day before it - that, not "a fixed period closed", is what can be missing.
            period = expected_rolling_window(today)
        else:
            period = latest_closed_period(today, max_age_days=PERIOD_LENGTH_DAYS)
        if period is None:
            return "no closed period to check"
        start, end = period[0].isoformat(), period[1].isoformat()
        from src.common.db import biweekly_period_exists, get_connection
        conn = get_connection()
        try:
            exists = biweekly_period_exists(conn, end)
        finally:
            conn.close()
        if exists:
            return f"latest closed period {start}..{end} is in tracker.db"
        return (
            f"*** WARNING: period {start}..{end} ended {(today - period[1]).days} day(s) ago and has NO "
            f"report in tracker.db - the overnight run (scripts/biweekly_autorun.py) did not produce it. "
            f"Check automation_state/logs/biweekly_*.log, or run it by hand: "
            f"python -m src.reporting.synthesize_biweekly --start {start} --end {end} ***"
        )
    except Exception as e:
        return f"check failed ({e!r})"


# Daily synthesize input (articles of one report date) above which the run only WARNS. Stage 1 groups all of a
# day's articles in one call (STAGE1_MAX_TOKENS = 20,000 since 30.10). Days of 466 (30.10) and 449 (6.11) articles ran
# without a problem (output 14.0k and 11.9k tokens); the output ceiling is estimated at about 600-750 articles
# (PROJECT_LOG 4.128: 2,500 + ~23 tokens per article, measured over 17 days), and the 85% near-ceiling warning
# (17,000 tokens) at about 630. The old estimate of 450-480 assumed the former 16,000 ceiling. The value 320 is kept:
# it only decides when the note appears. Never blocks.
SYNTHESIS_VOLUME_WARN_THRESHOLD = 320


def extract_skip_notes(stdout: str) -> list[str]:
    """Lines extract.py printed for files it skipped on its per-file timeout (informational; the step itself exits 0)."""
    marker = "SKIPPED (file timeout):"
    return [line.split(marker, 1)[1].strip() for line in (stdout or "").splitlines() if marker in line]


def parse_ocr_summary(stdout: str) -> dict:
    """The JSON summary the OCR stage prints as its last line, or an empty summary if it is missing or unreadable (the stage is
    never fatal, so a missing summary just means nothing was recovered)."""
    empty = {"recovered": [], "failed": [], "unavailable": [], "skipped": [], "over_file_cap": [], "pages": 0, "note": None}
    try:
        for line in reversed((stdout or "").strip().splitlines()):
            line = line.strip()
            if line.startswith("{"):
                data = json.loads(line)
                return {**empty, **data}
    except Exception:  # noqa: BLE001
        pass
    return empty


def ocr_screening_plan(good_files: list[dict], suspects: list[dict], needs_ocr: list[dict], summary: dict) -> tuple[list[dict], list[dict], list[dict]]:
    """After the OCR stage: (files to screen by name, files kept out of screening, holds to record).
    Files recovered by OCR join the screening list; files that were candidates but not recovered (failed, unavailable, skipped as
    a byte-identical duplicate, or missing from the summary altogether) are kept out. Pure."""
    recovered = {r["id"] for r in summary.get("recovered", [])}
    reasons = {r["id"]: r.get("reason") for key in ("failed", "unavailable", "skipped") for r in summary.get(key, [])}
    to_screen = list(good_files) + [n for n in needs_ocr if n["id"] in recovered]
    excluded, holds = list(suspects), []
    for n in needs_ocr:
        if n["id"] in recovered:
            continue
        reason = reasons.get(n["id"]) or "image-only edition, not recovered by the OCR stage"
        excluded.append({"id": n["id"], "file_name": n["file_name"], "reason": reason})
        holds.append({"id": n["id"], "reason": "OCR stage: " + reason})
    return to_screen, excluded, holds


def carryover_text_files(conn, skip_ids: set[int]) -> list[dict]:
    """Files from an earlier day that still have unscreened pages WITH real text and no screening hold - e.g. an extract that ended in
    its per-file timeout and finished the next day (the report says it "joins tomorrow's report"). The health check is scoped to
    today's report_date, so in OCR mode (screen by file, never blanket) such a file would otherwise never be screened. Image-only files
    held on earlier days carry a hold reason or have no text and are deliberately NOT returned (a blanket pass over them is what moved
    34 report_dates on 2026-12-04). Never raises."""
    try:
        rows = conn.execute(
            "SELECT df.id, df.file_name FROM downloaded_files df WHERE df.screening_hold_reason IS NULL AND EXISTS ("
            " SELECT 1 FROM extracted_pages ep WHERE ep.file_id = df.id AND LENGTH(TRIM(COALESCE(ep.raw_text, ''))) >= 100"
            " AND NOT EXISTS (SELECT 1 FROM page_screening ps WHERE ps.file_id = ep.file_id AND ps.page_number = ep.page_number))"
            " ORDER BY df.id").fetchall()
    except Exception:  # noqa: BLE001 - bookkeeping only
        return []
    return [{"id": r[0], "file_name": r[1]} for r in rows if r[0] not in skip_ids]


def record_screening_holds(log, entries: list[dict]) -> None:
    """Persist why each file was kept out of screening, so a later report_date shift can explain itself."""
    from src.common.db import get_connection, record_screening_hold
    conn = get_connection()
    try:
        for entry in entries:
            record_screening_hold(conn, entry["id"], entry.get("reason") or "excluded from screening by the daily run")
    except Exception as e:  # the hold reason is bookkeeping - never fail the day over it
        log(f"Could not record screening hold reasons ({e!r}).")
    finally:
        conn.close()


def report_date_shift_notes(today: str) -> list[str]:
    """One line per file whose report_date was moved onto `today` by its first screening (db.claim_report_date_on_first_scan)."""
    try:
        from src.common.db import get_connection, get_report_date_shifts
        conn = get_connection()
        try:
            rows = get_report_date_shifts(conn, today)
        finally:
            conn.close()
        notes = []
        for r in rows:
            reason = r["screening_hold_reason"] or (
                f"no reason recorded - not screened on its download day (downloaded "
                f"{datetime.fromisoformat(r['downloaded_at']).astimezone():%H:%M} local)"
            )
            notes.append(f"{r['newspaper']} / {r['file_name']}: download-day report {r['report_date_original']} -> "
                         f"first screened {r['report_date']} ({reason})")
        return notes
    except Exception as e:
        return [f"check failed ({e!r})"]


def synthesis_volume_note(today: str) -> tuple[str, bool]:
    """(text, is_warning) - how many articles synthesize will receive for `today`."""
    try:
        from src.common.db import count_articles_for_date, get_connection
        conn = get_connection()
        try:
            n = count_articles_for_date(conn, today)
        finally:
            conn.close()
    except Exception as e:
        return f"check failed ({e!r})", False
    if n > SYNTHESIS_VOLUME_WARN_THRESHOLD:
        return (f"*** WARNING: unusual synthesize input volume ({n} articles, above the {SYNTHESIS_VOLUME_WARN_THRESHOLD} "
                f"threshold; days of 449 and 466 articles ran fine, the estimated stage-1 ceiling is about 600-750 "
                f"articles with STAGE1_MAX_TOKENS=20,000) - "
                f"check the result by hand before approving ***"), True
    return f"{n} articles (threshold {SYNTHESIS_VOLUME_WARN_THRESHOLD})", False


NAME_LEAK_FLAG_PREFIX = "NEWSPAPER NAME IN HEBREW LETTERS"


def name_leak_attention_notes(today: str) -> list[str]:
    """Lines of review_flags/<today>.txt that report a newspaper name written in Hebrew letters in published text.
    Read-only; empty when there are none or the file does not exist. Never raises."""
    try:
        path = PROJECT_ROOT / "data" / "processed" / "review_flags" / f"{today}.txt"
        if not path.exists():
            return []
        return [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.startswith(NAME_LEAK_FLAG_PREFIX)]
    except Exception as e:  # noqa: BLE001
        return [f"check failed ({e!r})"]


FOREIGN_REPAIR_FAILED_OUTCOME = "foreign_repair_failed"


def foreign_repair_attention_notes(today: str) -> list[str]:
    """One line per topic whose foreign-script repair failed today (outcome foreign_repair_failed in
    review_flags/<today>.stage2_events.json). Read-only; empty when there are none or the file does not exist. Never raises."""
    try:
        path = PROJECT_ROOT / "data" / "processed" / "review_flags" / f"{today}.stage2_events.json"
        if not path.exists():
            return []
        events = json.loads(path.read_text(encoding="utf-8")).get("events", [])
        return [f"foreign-script repair failed for '{e.get('topic', '?')}' (article_ids={e.get('article_ids')}): {e.get('detail', '')}"
                for e in events if e.get("outcome") == FOREIGN_REPAIR_FAILED_OUTCOME]
    except Exception as e:  # noqa: BLE001
        return [f"check failed ({e!r})"]


def foreign_repair_info_notes(today: str) -> list[str]:
    """One INFO line per topic whose foreign-script characters were repaired today (outcome resolved_by_foreign_repair in
    review_flags/<today>.stage2_events.json, with the broken->fixed pairs from the event detail). Informational only: a
    missing file, corrupt JSON or a missing/odd field yields an EMPTY list and nothing is ever raised."""
    try:
        path = PROJECT_ROOT / "data" / "processed" / "review_flags" / f"{today}.stage2_events.json"
        if not path.exists():
            return []
        events = json.loads(path.read_text(encoding="utf-8"))["events"]
        seen, notes = set(), []
        for e in events:
            if e.get("kind") == "foreign_script_chars" and e.get("outcome") == "resolved_by_foreign_repair" and e.get("topic") not in seen:
                seen.add(e.get("topic"))
                notes.append(f"foreign-script repair applied in '{e.get('topic', '?')}' (article_ids={e.get('article_ids')}): "
                             + str(e.get("detail", "")).split("repaired: ", 1)[-1])
        return notes
    except Exception:  # noqa: BLE001 - INFO only, never affects the run
        return []


def load_env() -> None:
    """Same convention as every pipeline script - python-dotenv from .env at
    the project root, no new dependency (already in requirements.txt)."""
    from dotenv import load_dotenv
    load_dotenv(PROJECT_ROOT / ".env")


# --- keep the machine awake for the duration of a run (added 2026-12-09) ---------------------------------------------
# On 2026-12-08 the laptop sat in Modern Standby from ~12:30; the 15:00 wake timer fired only at 15:33 and the machine
# stayed throttled, so the unittest gate took 9,270 s and failed. SetThreadExecutionState(ES_CONTINUOUS |
# ES_SYSTEM_REQUIRED) tells Windows the system is in use until released; it is per-thread, so it is taken and released
# on the main thread, which blocks in subprocess.run for the whole run. It does not change any power setting and does
# nothing on a non-Windows host.
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def _set_execution_state(flags: int) -> int:
    import ctypes
    return ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags))


def prevent_system_sleep(log=None):
    """Request 'system required' until the returned release() is called. Never raises."""
    if os.name != "nt":
        return lambda: None
    try:
        _set_execution_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    except Exception as exc:  # a failed request must not stop the run
        if log:
            log(f"  could not request keep-awake ({exc}); continuing without it")
        return lambda: None
    if log:
        log("  keep-awake requested for the duration of the run (SetThreadExecutionState)")

    def release() -> None:
        try:
            _set_execution_state(ES_CONTINUOUS)
        except Exception:
            pass
    return release


def main() -> int:
    load_env()
    today = date.today().isoformat()
    log, fh, log_path = log_open(today)
    log(f"=== daily_autorun.py starting for {today} ===")
    release_sleep_lock = prevent_system_sleep(log)
    try:
        return _run_day(today, log, fh, log_path)
    finally:
        release_sleep_lock()


def _run_day(today, log, fh, log_path) -> int:

    try:
        if PAUSE_FLAG.exists():
            log(f"Skipped: {PAUSE_FLAG.name} present (manual pause). Not counted as a failure, no email sent.")
            return 0

        if KILLSWITCH_FLAG.exists():
            log("Skipped: killswitch.flag present from an earlier run - automation stays off until a human "
                "clears it by hand (delete the file, and re-enable the scheduled task if it was disabled).")
            send_email_safely(
                log,
                f"[Geopolitics Tracker] Automation still paused (kill-switch) - {today}",
                f"The kill-switch tripped on an earlier day and hasn't been cleared yet.\n"
                f"No pipeline run was attempted today.\n\n"
                f"To resume: delete {KILLSWITCH_FLAG} and re-enable the '{SCHEDULED_TASK_NAME}' scheduled task, "
                f"then investigate the failures logged under automation_state/logs/ first.\n",
            )
            return 0

        config = load_json(CONFIG_FILE, {"remaining_runs": None, "end_date": None})
        if config.get("end_date") and today > config["end_date"]:
            log(f"Stopping: end_date {config['end_date']} has passed.")
            disable_scheduled_task(log)
            send_email_safely(
                log,
                f"[Geopolitics Tracker] Automation window ended - {today}",
                f"config.json's end_date ({config['end_date']}) has passed. The scheduled task has been "
                f"disabled (no pipeline run happened today). Edit automation_state/config.json and "
                f"re-enable the scheduled task if you want it to keep running.\n",
            )
            return 0
        if config.get("remaining_runs") is not None and config["remaining_runs"] <= 0:
            log("Stopping: remaining_runs quota exhausted.")
            disable_scheduled_task(log)
            send_email_safely(
                log,
                f"[Geopolitics Tracker] Automation run quota exhausted - {today}",
                f"config.json's remaining_runs reached 0. The scheduled task has been disabled (no pipeline "
                f"run happened today). Edit automation_state/config.json and re-enable the scheduled task "
                f"if you want it to keep running.\n",
            )
            return 0

        state = load_json(STATE_FILE, {"consecutive_failures": 0, "last_run_date": None, "last_run_status": None})
        results: dict[str, StepResult] = {}
        extract_skips: list[str] = []
        day_ok = True

        # --- sanity gate ---
        r = run_unittest_gate(log)
        results["unittest"] = r
        day_ok = r.ok

        # --- ingestion + corruption pre-screen ---
        if day_ok:
            fetch_timeout, fetch_timeout_source, fetch_timeout_notes = resolve_fetch_timeout(
                os.environ.get(FETCH_TIMEOUT_ENV), config.get(FETCH_TIMEOUT_CONFIG_KEY))
            for note in fetch_timeout_notes:
                log(note)
            TIMEOUTS["fetch"] = fetch_timeout
            log(f"fetch timeout: {fetch_timeout}s (source: {fetch_timeout_source})")
            r = run_step(log, "fetch", ["src.ingestion.fetch"])
            results["fetch"] = r
            day_ok = r.ok

        suspects: list[dict] = []
        good_files: list[dict] = []
        needs_ocr: list[dict] = []
        ocr_on = bool(config.get("ocr_stage", False))
        ocr_summary: dict | None = None
        if day_ok:
            # --date (not the default pending-only scope) so this is robust even if something
            # already extracted one of today's files before this step ran (observed once in
            # testing - see scripts/pdf_health_check.py's --date docstring for why).
            ocr_on = bool(config.get("ocr_stage", False))
            health_args = ["scripts.pdf_health_check", "--date", today, "--json"] + (["--ocr-aware"] if ocr_on else [])
            r = run_step(log, "pdf_health_check", health_args)
            results["pdf_health_check"] = r
            day_ok = r.ok
            if day_ok:
                try:
                    summary = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
                    suspects = summary.get("suspects", [])
                    good_files = summary.get("ok", [])
                    needs_ocr = summary.get("needs_ocr", [])
                    for w in summary.get("warnings", []):
                        log(f"pdf_health_check WARNING (non-blocking, file is screened as usual): {w['file_name']} - {w['reason']}")
                    if suspects:
                        record_screening_holds(log, suspects)
                except Exception as e:
                    log(f"Could not parse pdf_health_check --json output ({e!r}) - treating as no suspects, "
                        f"screen.py will run its normal blanket pass.")

        if day_ok:
            r = run_step(log, "extract", ["src.extraction.extract"], kill_tree=True)   # a timeout must not leave a per-file child running and writing to the DB (2026-12-23)
            results["extract"] = r
            day_ok = r.ok
            for note in extract_skip_notes(r.stdout):
                extract_skips.append(note)
                log(f"EXTRACT_SKIPPED: {note}")

        if day_ok and ocr_on and needs_ocr:
            # Optional and never fatal: whatever happens here, the day continues exactly as it did before the OCR stage existed.
            ids = ",".join(str(n["id"]) for n in needs_ocr)
            log(f"OCR stage: {len(needs_ocr)} image-only file(s) to read: " + ", ".join(n["file_name"] for n in needs_ocr))
            try:
                r = run_step(log, "ocr", ["src.extraction.ocr", "--date", today, "--ids", ids])
                results["ocr"] = r
                ocr_summary = parse_ocr_summary(r.stdout)
            except Exception as e:  # noqa: BLE001
                log(f"OCR stage crashed in the wrapper ({e!r}) - continuing without OCR.")
                ocr_summary = parse_ocr_summary("")
            to_screen, excluded, holds = ocr_screening_plan(good_files, suspects, needs_ocr, ocr_summary)
            if holds:
                record_screening_holds(log, holds)
            log(f"OCR stage result: {len(ocr_summary['recovered'])} recovered, {len(holds)} kept out of screening "
                f"({ocr_summary.get('note') or 'no note'})")
            good_files, suspects = to_screen, excluded
        elif day_ok and needs_ocr:
            # health check ran in OCR-aware mode only when ocr_on, so this cannot happen; guard anyway: keep them out of screening.
            suspects = suspects + [{"id": n["id"], "file_name": n["file_name"], "reason": "needs OCR, OCR stage off"} for n in needs_ocr]

        if day_ok:
            # In OCR mode the health check never reports SUSPECT, so `suspects` is empty even while older image-only files
            # (held on earlier days) still wait unscreened. A blanket pass would then "first-screen" them as empty pages and
            # move their report_date onto today (seen 2026-12-04: 34 files). Screen by file whenever OCR mode is on.
            if suspects or ocr_on:
                names = ", ".join(s["file_name"] for s in suspects)
                log(f"pdf_health_check flagged {len(suspects)} SUSPECT file(s), excluded from screening: {names}")
                screen_ok = True
                if ocr_on:
                    try:
                        from src.common.db import get_connection
                        _conn = get_connection()
                        try:
                            carry = carryover_text_files(_conn, {f["id"] for f in good_files} | {f["id"] for f in suspects})
                        finally:
                            _conn.close()
                    except Exception as e:  # noqa: BLE001
                        carry = []
                        log(f"Could not look for carry-over files ({e!r}).")
                    if carry:
                        log("Carry-over file(s) from an earlier day with unscreened text pages, screened by file: "
                            + ", ".join(c["file_name"] for c in carry))
                    good_files = good_files + carry
                for entry in good_files:
                    r = run_step(log, "screen", ["src.analysis.screen", "--file", entry["file_name"]])
                    screen_ok = screen_ok and r.ok
                results["screen"] = StepResult("screen", screen_ok, None, "", "")
                day_ok = screen_ok
            else:
                r = run_step(log, "screen", ["src.analysis.screen"])
                results["screen"] = r
                day_ok = r.ok

        shift_notes = report_date_shift_notes(today)
        for note in shift_notes:
            log(f"REPORT_DATE_SHIFT: {note}")

        if day_ok:
            r = run_step(log, "analyze", ["src.analysis.analyze"])
            results["analyze"] = r
            day_ok = r.ok

        volume_note = "not checked (an earlier step failed)"
        # --- synthesize: exactly one retry, then abort-the-day on failure ---
        if day_ok:
            volume_note, _ = synthesis_volume_note(today)
            log(f"Synthesize input volume: {volume_note}")
            r = run_step(log, "synthesize", ["src.reporting.synthesize", "--date", today])
            if not r.ok:
                log("synthesize failed once - retrying (allowed exactly once per the failure policy).")
                r = run_step(log, "synthesize", ["src.reporting.synthesize", "--date", today])
            results["synthesize"] = r
            day_ok = r.ok
            if not day_ok:
                log("synthesize failed twice - aborting today's run entirely (no render/publish/git).")

        leak_notes = name_leak_attention_notes(today) if day_ok else []
        for note in leak_notes:
            log(f"ATTENTION: {note}")
        foreign_notes = foreign_repair_attention_notes(today) if day_ok else []
        for note in foreign_notes:
            log(f"ATTENTION: {note}")

        if day_ok:
            r = run_step(log, "orphan_review", ["scripts.orphan_review"])
            results["orphan_review"] = r  # informational only - never fails the day (see CLAUDE.md: report, don't fix silently)

        if day_ok:
            r = run_step(log, "render", ["src.reporting.render", "--date", today])
            results["render"] = r
            day_ok = r.ok

        biweekly_note = missing_biweekly_period_warning(date.fromisoformat(today))
        log(f"Biweekly period check: {biweekly_note}")

        if day_ok:
            r = run_step(log, "publish", ["src.publishing.publish"])
            results["publish"] = r
            day_ok = r.ok

        git_note = "not attempted (an earlier step failed)"
        if day_ok:
            git_ok, git_note = do_git_sequence(log, today)
            day_ok = git_ok

        # --- state + kill-switch ---
        if day_ok:
            state["consecutive_failures"] = 0
        else:
            state["consecutive_failures"] = state.get("consecutive_failures", 0) + 1
        state["last_run_date"] = today
        state["last_run_status"] = "success" if day_ok else "failure"
        save_json(STATE_FILE, state)

        if config.get("remaining_runs") is not None:
            config["remaining_runs"] -= 1
            save_json(CONFIG_FILE, config)

        killswitch_tripped = False
        if state["consecutive_failures"] >= CONSECUTIVE_FAILURE_LIMIT:
            killswitch_tripped = True
            KILLSWITCH_FLAG.parent.mkdir(parents=True, exist_ok=True)
            KILLSWITCH_FLAG.write_text(
                f"Tripped {datetime.now().isoformat()} after "
                f"{state['consecutive_failures']} consecutive failed day(s).\n",
                encoding="utf-8",
            )
            disable_scheduled_task(log)

        # --- informational only: read after the day's result is final; never feeds any success condition ---
        info_notes = foreign_repair_info_notes(today)
        for note in info_notes:
            log(f"INFO: {note}")

        # --- email summary ---
        lines = [f"Daily automation run for {today}", ""]
        for name, r in results.items():
            if isinstance(r, StepResult):
                status = ("OK" + (f" ({r.note})" if r.note else "")) if r.ok else f"FAILED (exit={r.returncode}{', ' + r.note if r.note else ''})"
            else:
                status = "?"
            lines.append(f"  {name}: {status}")
        if extract_skips:
            lines.append(f"  *** WARNING: {len(extract_skips)} file(s) skipped by extract (per-file timeout), left pending - "
                         f"they will join the NEXT day's report (REPORT_DATE_SHIFT) unless handled by hand: ***")
            lines += [f"    - {note}" for note in extract_skips]
        if ocr_summary is not None:
            lines.append(f"  OCR stage: {len(ocr_summary['recovered'])} file(s) recovered ({ocr_summary.get('pages', 0)} pages), "
                         f"{len(ocr_summary['failed'])} failed, {len(ocr_summary['unavailable'])} unavailable"
                         + (f", {len(ocr_summary['over_file_cap'])} over the per-file page cap ("
                            + ", ".join(f"{o['file_name']}: {o['pages']} pages" for o in ocr_summary['over_file_cap']) + ")"
                            if ocr_summary.get("over_file_cap") else "")
                         + (f" - {ocr_summary['note']}" if ocr_summary.get("note") else ""))
        if leak_notes:
            lines.append(f"  *** ATTENTION: {len(leak_notes)} newspaper name(s) in Hebrew letters remain in today's published "
                         f"Hebrew text after the rewrite and the targeted repair (published as is, flagged in review_flags): ***")
            lines += [f"    - {note}" for note in leak_notes]
        if foreign_notes:
            lines.append(f"  *** ATTENTION: {len(foreign_notes)} topic(s) fell back per article because the targeted repair of "
                         f"foreign-script characters failed: ***")
            lines += [f"    - {note}" for note in foreign_notes]
        lines += [f"  INFO: {note}" for note in info_notes]
        lines.append(f"  biweekly check: {biweekly_note}")
        lines.append(f"  synthesize input volume: {volume_note}")
        if shift_notes:
            lines.append(f"  *** WARNING: {len(shift_notes)} file(s) joined today's report because they were first screened "
                         f"after their download day (not screened on the day they were downloaded): ***")
            lines += [f"    - {note}" for note in shift_notes]
        else:
            lines.append("  report_date shifts: none")
        lines.append(f"  git: {'OK' if day_ok else 'FAILED'} ({git_note})")
        lines += [
            "",
            f"Overall: {'SUCCESS' if day_ok else 'FAILURE'}",
            f"Consecutive failed days: {state['consecutive_failures']}",
        ]
        if config.get("remaining_runs") is not None:
            lines.append(f"Remaining scheduled runs after today: {config['remaining_runs']}")
        if killswitch_tripped:
            lines += [
                "",
                "*** KILL-SWITCH TRIPPED ***",
                f"{CONSECUTIVE_FAILURE_LIMIT} consecutive failed days reached - the scheduled task has been "
                f"disabled and automation_state/killswitch.flag written. Nothing more will run automatically "
                f"until you investigate and clear it by hand.",
            ]
        lines += ["", f"Full log: {log_path}"]
        subject = f"[Geopolitics Tracker] Daily run {'OK' if day_ok else 'FAILED'} - {today}"
        if killswitch_tripped:
            subject = f"[Geopolitics Tracker] AUTOMATION PAUSED (kill-switch) - {today}"
        send_email_safely(log, subject, "\n".join(lines))

        log(f"=== daily_autorun.py finished for {today}: {'success' if day_ok else 'failure'} ===")
        return 0 if day_ok else 1
    finally:
        fh.close()


if __name__ == "__main__":
    sys.exit(main())
