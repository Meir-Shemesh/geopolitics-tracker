"""Low-level pieces of the OCR stage: page rendering, the hand-off to the interactive OCR helper, and the pure rules that judge
OCR text. No database access here (see src/extraction/ocr.py).

Why a helper task: Windows.Media.Ocr is only available to a process in the user's interactive desktop session. The daily pipeline
runs from Task Scheduler in a non-interactive context, so it hands pages to the interactive scheduled task "GeoOcrHelper"
(scripts/ocr_helper.ps1, registered by scripts/register_ocr_helper_task.ps1) through a job folder, starts it with
`schtasks /run`, and waits for the DONE marker. If the task is missing or no interactive session exists, nothing starts and the
caller gets OcrUnavailable; the stage then skips (it is never fatal)."""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONFIG_FILE = PROJECT_ROOT / "automation_state" / "config.json"


def _local_root() -> Path:
    """%LOCALAPPDATA%/geopolitics: outside the repository and outside OneDrive (page images are large and must never be synced or committed)."""
    base = os.environ.get("LOCALAPPDATA")
    return Path(base) / "geopolitics" if base else Path.home() / ".geopolitics"


def jobs_dir_from_config(config_file: Path = CONFIG_FILE) -> Path:
    """Work folder for page images: config.json "ocr_jobs_dir" if set, else <LOCALAPPDATA>/geopolitics/ocr_jobs."""
    try:
        value = json.loads(config_file.read_text(encoding="utf-8")).get("ocr_jobs_dir")
    except (OSError, ValueError):
        value = None
    return Path(value) if value else _local_root() / "ocr_jobs"


JOBS_DIR = jobs_dir_from_config()
# The helper task cannot know a configurable folder, so the pointer to the current job lives at one fixed place.
POINTER_FILE = _local_root() / "ocr_current.txt"
HELPER_TASK_NAME = "GeoOcrHelper"
HELPER_SCRIPT = PROJECT_ROOT / "scripts" / "ocr_helper.ps1"
RENDER_WIDTH_PX = 2000                 # the width the quality checks of 2026-11-30 were made at
START_WAIT_SECONDS = 90                # the helper must write STARTED within this long per attempt, otherwise it did not run
START_ATTEMPTS = 2
POLL_SECONDS = 2.0

# A page that yields at least this many characters (tradingref lines not counted) is a real newspaper page.
REAL_PAGE_MIN_CHARS = 800
# Known corruption signature: pages that carry an advertisement for this domain instead of the newspaper.
TRADINGREF_MARKER = "tradingref.com"
SAMPLE_PAGE_COUNT = 3


class OcrUnavailable(Exception):
    """The helper could not be started or did not answer in time."""


# ----- pure rules ---------------------------------------------------------------------------------------------------------------
def sample_page_indexes(n_pages: int, count: int = SAMPLE_PAGE_COUNT) -> list[int]:
    """`count` page indexes (0-based) spread over the document: the middle of each of `count` equal slices. A short document
    returns every page. Never page 0 on its own: covers are bare images, so the sample must reach into the body."""
    if n_pages <= 0:
        return []
    if n_pages <= count:
        return list(range(n_pages))
    return sorted({min(n_pages - 1, int((i + 0.5) * n_pages / count)) for i in range(count)})


def strip_tradingref(text: str | None) -> str:
    """The text without any line that mentions the tradingref.com advertisement."""
    return "\n".join(line for line in (text or "").splitlines() if TRADINGREF_MARKER not in line.lower())


def real_chars(text: str | None) -> int:
    return len(strip_tradingref(text).strip())


def is_real_edition(sample_texts: list[str | None]) -> bool:
    """A real newspaper if at least one sampled page returns REAL_PAGE_MIN_CHARS characters, tradingref lines ignored."""
    return any(real_chars(t) >= REAL_PAGE_MIN_CHARS for t in sample_texts)


# ----- rendering ----------------------------------------------------------------------------------------------------------------
def render_pages(pdf_path: Path, page_indexes: list[int], out_dir: Path, name_prefix: str, width: int = RENDER_WIDTH_PX) -> dict[int, Path]:
    """Renders the given 0-based pages of a PDF to grayscale PNGs named <prefix>_p<NNN>.png. Returns {page_index: png path}.
    The PDF is only read."""
    import pypdfium2 as pdfium
    out_dir.mkdir(parents=True, exist_ok=True)
    pdf = pdfium.PdfDocument(str(pdf_path))
    try:
        result = {}
        for i in page_indexes:
            page = pdf[i]
            png = out_dir / f"{name_prefix}_p{i + 1:03d}.png"
            page.render(scale=width / page.get_width()).to_pil().convert("L").save(png)
            result[i] = png
        return result
    finally:
        pdf.close()


def page_count(pdf_path: Path) -> int:
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(str(pdf_path))
    try:
        return len(pdf)
    finally:
        pdf.close()


# ----- the hand-off -------------------------------------------------------------------------------------------------------------
def _task_running() -> bool:
    """True while the helper task has an instance running (a second `schtasks /Run` during that time is silently dropped:
    schtasks-created tasks ignore a new instance while one runs, which cost a 120 s wait on the first real test)."""
    r = subprocess.run(["schtasks", "/Query", "/TN", HELPER_TASK_NAME, "/FO", "LIST"], capture_output=True, text=True, timeout=60,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return r.returncode == 0 and any(line.strip().lower().startswith("status:") and "running" in line.lower() for line in r.stdout.splitlines())


def _wait_task_idle(max_wait: float = 90.0, poll: float = 2.0) -> None:
    t0 = time.time()
    while time.time() - t0 < max_wait and _task_running():
        time.sleep(poll)


def _end_helper(mode: str, max_wait: float = 60.0) -> None:
    """After a file ran out of time: ends the helper task (it would otherwise keep working through the images of the file we gave up
    on, and the next file's `schtasks /Run` would be dropped as a second instance) and waits until the task is idle. Never raises:
    a failure here only costs the next file its start attempts, which already degrade to OcrUnavailable. Mode 'direct' has no task."""
    if mode != "task":
        return
    try:
        subprocess.run(["schtasks", "/End", "/TN", HELPER_TASK_NAME], capture_output=True, text=True, timeout=60,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        _wait_task_idle(max_wait=max_wait)
    except Exception:  # noqa: BLE001
        pass


def _start_helper(job: Path, mode: str) -> None:
    """mode 'task' starts the interactive scheduled task; mode 'direct' runs the helper script in this process tree (for a
    developer sitting in an interactive session; also what the tests of this module never use)."""
    POINTER_FILE.parent.mkdir(parents=True, exist_ok=True)
    POINTER_FILE.write_text(str(job), encoding="utf-8")
    if mode == "direct":
        subprocess.Popen(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(HELPER_SCRIPT), "-Job", str(job)],
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return
    _wait_task_idle()
    r = subprocess.run(["schtasks", "/Run", "/TN", HELPER_TASK_NAME], capture_output=True, text=True, timeout=60,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        raise OcrUnavailable(f"schtasks /Run {HELPER_TASK_NAME} failed (exit {r.returncode}): {(r.stderr or r.stdout).strip()[:200]}")


def ocr_pngs(pngs: dict[str, Path], timeout_seconds: float, mode: str = "task", job_name: str | None = None,
             start_wait: float = START_WAIT_SECONDS, poll: float = POLL_SECONDS, starter=_start_helper, ender=_end_helper) -> dict[str, str]:
    """OCRs the given {key: png path} through the helper and returns {key: text}. Keys whose page failed are missing from the
    result. Raises OcrUnavailable if the helper never started or reported a fatal error, TimeoutError if it did not finish in
    `timeout_seconds` (the helper task is ended and waited for first; the pages it finished are returned inside the exception's `partial` attribute)."""
    job = JOBS_DIR / (job_name or time.strftime("job_%Y%m%d_%H%M%S"))
    if job.exists():
        shutil.rmtree(job)
    (job / "png").mkdir(parents=True)
    key_of = {}
    for i, (key, src) in enumerate(pngs.items()):
        name = f"{i:05d}"
        shutil.copyfile(src, job / "png" / f"{name}.png")
        key_of[name] = key
    starter(job, mode)
    t0 = time.time()
    started = False
    attempts = 1
    while True:
        if (job / "STARTED").exists():
            started = True
        if (job / "DONE").exists():
            break
        elapsed = time.time() - t0
        if not started and elapsed > start_wait * attempts:
            if attempts < START_ATTEMPTS:
                attempts += 1                      # one more request: the first may have been dropped while a previous instance exited
                starter(job, mode)
                continue
            raise OcrUnavailable(f"the OCR helper did not start within {start_wait * attempts:.0f}s (no interactive session, or the task is not registered)")
        if elapsed > timeout_seconds:
            err = TimeoutError(f"OCR job {job.name} not finished after {timeout_seconds:.0f}s")
            ender(mode)                              # stop the helper first, so the pages it finishes meanwhile are collected below
            err.partial = _collect(job, key_of)
            raise err
        time.sleep(poll)
    if (job / "FATAL").exists():
        raise OcrUnavailable("OCR helper reported: " + (job / "FATAL").read_text(encoding="utf-8", errors="replace").strip()[:200])
    return _collect(job, key_of)


def _collect(job: Path, key_of: dict[str, str]) -> dict[str, str]:
    out = {}
    for name, key in key_of.items():
        f = job / "out" / f"{name}.txt"
        if f.exists():
            out[key] = f.read_text(encoding="utf-8", errors="replace")
    return out


def cleanup_job(job_name: str) -> None:
    shutil.rmtree(JOBS_DIR / job_name, ignore_errors=True)


def prune_old_jobs(keep_days: int = 1) -> int:
    """Deletes job and work folders older than `keep_days` (they hold page images; only the sample pages of the last day are kept
    for debugging); returns how many were removed."""
    if not JOBS_DIR.exists():
        return 0
    cutoff = time.time() - keep_days * 86400
    n = 0
    for d in JOBS_DIR.iterdir():
        if d.is_dir() and d.stat().st_mtime < cutoff:
            shutil.rmtree(d, ignore_errors=True)
            n += 1
    return n
