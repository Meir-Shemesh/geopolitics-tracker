"""OCR stage: gives the image-only editions a text layer, between extraction and screening (optional, off by default).

Several MVP newspapers upload some editions as page images (Globe and Mail, USA Today, Guardian US, WaPo, parts of Guardian UK
and Daily Telegraph, ...). Extraction yields no text for them, so they never reach a report. This stage reads them with
Windows.Media.Ocr through the interactive helper task (src/extraction/ocr_engine.py) and writes the text into extracted_pages
(text_source = 'ocr'); screening and analysis then treat them like any other file.

Rules:
  - Off unless automation_state/config.json has "ocr_stage": true. Never fatal: every problem is reported in the output and
    the exit code is always 0, so the daily run continues exactly as it did without OCR.
  - Candidates: the files the health check marks as needing OCR (--ids), or, by hand, the files of --date whose pages hold
    almost no text. English OCR only: image editions of the German MVP papers are marked "OCR unavailable" (no de-DE OCR
    language is installed) and held out of screening.
  - Real-edition test before the full run: three pages spread over the document are OCR'd first; the file is real if at least
    one of them returns 800+ characters (lines mentioning tradingref.com are not counted). Otherwise it is held as suspect.
  - Caps: 600 pages a day, 250 pages for a single file (OCR_MAX_FILE_PAGES; larger files are held with a reason, config.json
    "ocr_max_file_pages" can only lower it), 15 minutes a file, 45 minutes for the stage. A file that times out keeps the pages it
    finished, and the helper task is ended (schtasks /End) and awaited before the next file starts.
  - A file that is byte-identical to an earlier file of the same newspaper that has usable text is not OCR'd (screening treats it as a
    duplicate); a twin without text does not excuse it.
  - Page images live outside the repository and OneDrive (<LOCALAPPDATA>/geopolitics/ocr_jobs, or config.json "ocr_jobs_dir") and
    a file's images are deleted as soon as its text is stored; only the sample pages are kept, for a day.
Last line of stdout is a JSON summary: {"recovered": [...], "failed": [...], "unavailable": [...], "skipped": [...], ...}."""
import argparse
import json
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

from src.common.db import REPORT_DATE_SQL, get_connection, init_db, record_screening_hold
from src.extraction import ocr_engine as eng

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONFIG_FILE = PROJECT_ROOT / "automation_state" / "config.json"
FLAG_KEY = "ocr_stage"
MODE_KEY = "ocr_mode"                      # "task" (default) or "direct"; only a developer in a session uses "direct"

MAX_PAGES_PER_DAY = 600   # raised 450 -> 600 on 2026-12-20; at the measured ~2.5 s/page that is ~25 min, inside the 45-minute stage budget
FILE_BUDGET_SECONDS = 15 * 60
STAGE_BUDGET_SECONDS = 45 * 60
LOW_TEXT_CHARS_PER_PAGE = 100              # a file averaging less than this is image-only
GERMAN_SOURCES = {"Die Welt", "Süddeutsche Zeitung", "Der Spiegel", "Frankfurter Allgemeine Zeitung", "Neue Zürcher Zeitung"}


def load_config(path: Path = CONFIG_FILE) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


MAX_PAGES_KEY = "ocr_max_pages"
MAX_FILE_PAGES_KEY = "ocr_max_file_pages"
OCR_MAX_FILE_PAGES = 250                   # a single file above this is not OCR'd; 90 -> 250 after the 164-page (12.12) and 198-page (19.12)
                                           # Telegraph weekend editions were held. 250 pages is ~10.5 min at ~2.5 s/page, inside the 15-minute file
                                           # budget. The daily cap (600) still applies to the total.
OVER_FILE_CAP_REASON = "מעל תקרת עמודים לקובץ, כנראה מהדורת סוף שבוע"


def resolve_max_file_pages(config: dict) -> int:
    """Per-file page cap: config.json "ocr_max_file_pages" (a positive integer; it can only LOWER the cap, never raise it above
    OCR_MAX_FILE_PAGES) or OCR_MAX_FILE_PAGES. An invalid value is ignored."""
    value = config.get(MAX_FILE_PAGES_KEY)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return min(value, OCR_MAX_FILE_PAGES)
    return OCR_MAX_FILE_PAGES


def resolve_max_pages(config: dict) -> int:
    """Daily page cap: config.json "ocr_max_pages" (a positive integer, never above MAX_PAGES_PER_DAY) or MAX_PAGES_PER_DAY.
    Lets the first day run with a lower cap (300) without a code change; an invalid value is ignored."""
    value = config.get(MAX_PAGES_KEY)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return min(value, MAX_PAGES_PER_DAY)
    return MAX_PAGES_PER_DAY


def ocr_enabled(config: dict | None = None) -> bool:
    return bool((load_config() if config is None else config).get(FLAG_KEY, False))


def find_candidates(conn, report_date: str, ids: list[int] | None = None) -> list[dict]:
    """Files to consider: the explicit ids, or the files of `report_date` that averaged under LOW_TEXT_CHARS_PER_PAGE characters
    a page and have no OCR text yet. Each: {id, file_name, newspaper, local_path, pages}."""
    if ids:
        marks = ",".join("?" * len(ids))
        rows = conn.execute(f"SELECT id, file_name, newspaper, local_path FROM downloaded_files WHERE id IN ({marks}) ORDER BY id", ids).fetchall()
    else:
        rows = conn.execute(
            f"""SELECT df.id, df.file_name, df.newspaper, df.local_path FROM downloaded_files df
                WHERE {REPORT_DATE_SQL} = ? AND df.extraction_status = 'completed'
                  AND (SELECT COUNT(*) FROM extracted_pages ep WHERE ep.file_id = df.id) > 0
                  AND (SELECT COALESCE(SUM(LENGTH(ep.raw_text)), 0) * 1.0 / COUNT(*) FROM extracted_pages ep WHERE ep.file_id = df.id) < ?
                  AND NOT EXISTS (SELECT 1 FROM extracted_pages ep WHERE ep.file_id = df.id AND ep.text_source = 'ocr')
                ORDER BY df.id""", (report_date, LOW_TEXT_CHARS_PER_PAGE)).fetchall()
    out = []
    for r in rows:
        n = conn.execute("SELECT COUNT(*) FROM extracted_pages WHERE file_id = ?", (r["id"],)).fetchone()[0]
        already = conn.execute("SELECT 1 FROM extracted_pages WHERE file_id = ? AND text_source = 'ocr' LIMIT 1", (r["id"],)).fetchone()
        if already or n == 0:
            continue
        out.append({"id": r["id"], "file_name": r["file_name"], "newspaper": r["newspaper"], "local_path": r["local_path"], "pages": n})
    return out


def has_usable_text(conn, file_id: int) -> bool:
    """True if the file has OCR text (any page with text_source = 'ocr') or averages at least LOW_TEXT_CHARS_PER_PAGE characters a page."""
    if conn.execute("SELECT 1 FROM extracted_pages WHERE file_id = ? AND text_source = 'ocr' LIMIT 1", (file_id,)).fetchone():
        return True
    row = conn.execute("SELECT COUNT(*), COALESCE(SUM(LENGTH(raw_text)), 0) FROM extracted_pages WHERE file_id = ?", (file_id,)).fetchone()
    return bool(row[0]) and row[1] / row[0] >= LOW_TEXT_CHARS_PER_PAGE


def identical_file_elsewhere(conn, candidate: dict) -> int | None:
    """id of an EARLIER downloaded file of the same newspaper with the same bytes (SHA-256) that has usable text, or None.
    A twin without text (never OCR'd, or failed) does not excuse this file: it is then OCR'd itself."""
    from src.analysis.screen import compute_file_hash
    mine = compute_file_hash(candidate["local_path"])
    if not mine:
        return None
    for r in conn.execute("SELECT id, local_path FROM downloaded_files WHERE id < ? AND newspaper IS ? ORDER BY id", (candidate["id"], candidate["newspaper"])).fetchall():
        if has_usable_text(conn, r["id"]) and compute_file_hash(r["local_path"]) == mine:
            return r["id"]
    return None


def write_ocr_pages(conn, file_id: int, texts: dict[int, str]) -> int:
    """Stores OCR text per 1-based page number into the existing extracted_pages rows (text_hash reset so screening recomputes it)."""
    n = 0
    for page_number, text in texts.items():
        cur = conn.execute("UPDATE extracted_pages SET raw_text = ?, text_source = 'ocr', text_hash = NULL WHERE file_id = ? AND page_number = ?", (text, file_id, page_number))
        n += cur.rowcount
    conn.commit()
    return n


def run(report_date: str, ids: list[int] | None = None, mode: str = "task", runner=eng.ocr_pngs, work_dir: Path | None = None,
        clock=time.monotonic, max_pages: int = MAX_PAGES_PER_DAY, file_budget: float = FILE_BUDGET_SECONDS,
        stage_budget: float = STAGE_BUDGET_SECONDS, conn=None, max_file_pages: int = OCR_MAX_FILE_PAGES) -> dict:
    """The stage. Returns the summary dict (also printed as the last line by main). Never raises for a per-file problem."""
    t0 = clock()
    summary = {"recovered": [], "failed": [], "unavailable": [], "skipped": [], "over_file_cap": [], "pages": 0, "seconds": 0.0, "note": None}
    own_conn = conn is None
    conn = conn or get_connection()
    init_db(conn)
    work = work_dir or (eng.JOBS_DIR / f"work_{datetime.now():%Y%m%d_%H%M%S}")
    try:
        candidates = find_candidates(conn, report_date, ids)
        print(f"OCR stage: {len(candidates)} candidate file(s) for {report_date}: " + ", ".join(f"{c['id']}:{c['newspaper']}" for c in candidates))
        # 1. cheap exclusions
        todo = []
        for c in candidates:
            if c["newspaper"] in GERMAN_SOURCES:
                reason = "image-only edition; OCR unavailable for German (no de-DE OCR language installed)"
                record_screening_hold(conn, c["id"], reason)
                summary["unavailable"].append({"id": c["id"], "file_name": c["file_name"], "reason": reason})
                print(f"  {c['file_name']}: {reason}")
                continue
            if c["pages"] > max_file_pages:
                reason = f"{OVER_FILE_CAP_REASON} ({c['pages']} עמודים, תקרה {max_file_pages})"
                record_screening_hold(conn, c["id"], reason)
                summary["failed"].append({"id": c["id"], "file_name": c["file_name"], "reason": reason})
                summary["over_file_cap"].append({"id": c["id"], "file_name": c["file_name"], "pages": c["pages"], "cap": max_file_pages})
                print(f"  {c['file_name']}: {reason}")
                continue
            twin = identical_file_elsewhere(conn, c)
            if twin is not None:
                summary["skipped"].append({"id": c["id"], "file_name": c["file_name"], "reason": f"byte-identical to file {twin}"})
                print(f"  {c['file_name']}: byte-identical to file {twin}, not OCR'd")
                continue
            if not Path(c["local_path"]).exists():
                summary["failed"].append({"id": c["id"], "file_name": c["file_name"], "reason": "file not found on disk"})
                continue
            todo.append(c)
        if not todo:
            return _finish(summary, t0, clock)

        # 2. real-edition test on three spread pages per file, one helper job for all files
        sample_pngs, sample_pages = {}, {}
        for c in todo:
            try:
                idx = eng.sample_page_indexes(c["pages"])
                for i, png in eng.render_pages(Path(c["local_path"]), idx, work / "sample", f"f{c['id']}").items():
                    sample_pngs[f"{c['id']}:{i}"] = png
                sample_pages[c["id"]] = idx
            except Exception as e:  # noqa: BLE001
                summary["failed"].append({"id": c["id"], "file_name": c["file_name"], "reason": f"could not render sample pages: {e!r}"})
        todo = [c for c in todo if c["id"] in sample_pages]
        if not todo:
            return _finish(summary, t0, clock)
        try:
            sample_texts = runner(sample_pngs, timeout_seconds=min(stage_budget, 10 * 60), mode=mode, job_name="sample")
        except eng.OcrUnavailable as e:
            summary["note"] = f"OCR unavailable: {e}"
            for c in todo:
                summary["failed"].append({"id": c["id"], "file_name": c["file_name"], "reason": summary["note"]})
            print("  " + summary["note"])
            return _finish(summary, t0, clock)
        except TimeoutError as e:
            sample_texts = getattr(e, "partial", {})
            summary["note"] = f"sample OCR timed out: {e}"
        real = []
        for c in todo:
            texts = [sample_texts.get(f"{c['id']}:{i}") for i in sample_pages[c["id"]]]
            if eng.is_real_edition(texts):
                real.append(c)
            else:
                reason = f"OCR sample: no sampled page returned {eng.REAL_PAGE_MIN_CHARS}+ characters ({[eng.real_chars(t) for t in texts]}) - not a real edition"
                record_screening_hold(conn, c["id"], reason)
                summary["failed"].append({"id": c["id"], "file_name": c["file_name"], "reason": reason})
                print(f"  {c['file_name']}: {reason}")

        # 3. full OCR of the real files, within the caps
        pages_left = max_pages
        for c in real:
            if clock() - t0 >= stage_budget:
                summary["failed"].append({"id": c["id"], "file_name": c["file_name"], "reason": "stage time budget used up before this file"})
                continue
            if c["pages"] > pages_left:
                summary["failed"].append({"id": c["id"], "file_name": c["file_name"], "reason": f"daily page cap: {c['pages']} pages, {pages_left} left of {max_pages}"})
                continue
            budget = min(file_budget, stage_budget - (clock() - t0))
            try:
                pngs = eng.render_pages(Path(c["local_path"]), list(range(c["pages"])), work / f"file_{c['id']}", f"f{c['id']}")
                texts = runner({str(i): p for i, p in pngs.items()}, timeout_seconds=budget, mode=mode, job_name=f"file_{c['id']}")
                timed_out = False
            except eng.OcrUnavailable as e:
                summary["failed"].append({"id": c["id"], "file_name": c["file_name"], "reason": f"OCR unavailable: {e}"})
                continue
            except TimeoutError as e:
                texts, timed_out = getattr(e, "partial", {}), True
            except Exception as e:  # noqa: BLE001
                summary["failed"].append({"id": c["id"], "file_name": c["file_name"], "reason": f"OCR failed: {e!r}"})
                continue
            done = {int(k) + 1: v for k, v in texts.items()}
            if not done:
                reason = "OCR returned no pages" + (" (timed out)" if timed_out else "")
                record_screening_hold(conn, c["id"], reason)
                summary["failed"].append({"id": c["id"], "file_name": c["file_name"], "reason": reason})
                continue
            write_ocr_pages(conn, c["id"], done)
            old_hold = conn.execute("SELECT screening_hold_reason FROM downloaded_files WHERE id = ?", (c["id"],)).fetchone()[0]
            if old_hold:   # an earlier hold (e.g. the pre-OCR pdf-lib SUSPECT) no longer applies; keep its text for the record
                record_screening_hold(conn, c["id"], f"recovered by the OCR stage (earlier hold: {old_hold[:160]})")
            shutil.rmtree(work / f"file_{c['id']}", ignore_errors=True)       # page images are not kept once their text is in the DB
            eng.cleanup_job(f"file_{c['id']}")
            pages_left -= c["pages"]
            summary["pages"] += len(done)
            chars = sum(len(t) for t in done.values())
            entry = {"id": c["id"], "file_name": c["file_name"], "pages_done": len(done), "pages_total": c["pages"], "chars": chars, "partial": timed_out or len(done) < c["pages"]}
            summary["recovered"].append(entry)
            print(f"  {c['file_name']}: {len(done)}/{c['pages']} pages, {chars} chars" + (" (PARTIAL)" if entry["partial"] else ""))
        return _finish(summary, t0, clock)
    except Exception as e:  # noqa: BLE001 - the stage must never fail the day
        summary["note"] = f"OCR stage error: {e!r}"
        print(summary["note"])
        done_ids = {r["id"] for r in summary["recovered"]} | {r["id"] for r in summary["failed"]} | {r["id"] for r in summary["unavailable"]} | {r["id"] for r in summary["skipped"]}
        try:
            for c in find_candidates(conn, report_date, ids):
                if c["id"] not in done_ids:
                    summary["failed"].append({"id": c["id"], "file_name": c["file_name"], "reason": summary["note"]})
        except Exception:  # noqa: BLE001
            pass
        return _finish(summary, t0, clock)
    finally:
        if own_conn:
            conn.close()
            eng.prune_old_jobs()


def _finish(summary: dict, t0: float, clock) -> dict:
    summary["seconds"] = round(clock() - t0, 1)
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"), help="report date (default: today)")
    ap.add_argument("--ids", help="comma-separated file ids (as marked by the health check); default: derive from the DB")
    ap.add_argument("--force", action="store_true", help="run even if the ocr_stage flag in automation_state/config.json is off (manual use)")
    args = ap.parse_args()
    config = load_config()
    if not args.force and not ocr_enabled(config):
        print("OCR stage disabled (automation_state/config.json: ocr_stage is not true).")
        print(json.dumps({"recovered": [], "failed": [], "unavailable": [], "skipped": [], "pages": 0, "seconds": 0.0, "note": "disabled"}))
        return 0
    ids = [int(x) for x in args.ids.split(",") if x.strip()] if args.ids else None
    summary = run(args.date, ids, mode=config.get(MODE_KEY, "task"), max_pages=resolve_max_pages(config), max_file_pages=resolve_max_file_pages(config))
    print(f"OCR stage done: {len(summary['recovered'])} file(s) recovered ({summary['pages']} pages), {len(summary['failed'])} failed, "
          f"{len(summary['unavailable'])} unavailable, {len(summary['skipped'])} skipped, {summary['seconds']}s")
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
