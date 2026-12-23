"""Shared SQLite tracking DB (data/processed/tracker.db) for the pipeline stages.

Tables are declared once in TABLE_COLUMNS below. init_db() both creates missing
tables and migrates existing ones by adding any column present in TABLE_COLUMNS
but missing from the actual table (checked via PRAGMA table_info) - so adding a
new column here is enough for existing tracker.db files to pick it up on the
next run, with no manual migration step or need to delete the DB.
"""

import os
import re
import sqlite3
import sys
import time
from datetime import date as date_cls
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "processed" / "tracker.db"

TABLE_COLUMNS: dict[str, dict[str, str]] = {
    "downloaded_files": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
        "channel": "TEXT NOT NULL",
        "message_id": "INTEGER NOT NULL",
        "file_name": "TEXT NOT NULL",
        "newspaper": "TEXT NOT NULL",
        "published_at": "TEXT NOT NULL",
        "downloaded_at": "TEXT NOT NULL",
        "local_path": "TEXT NOT NULL",
        "extraction_status": "TEXT NOT NULL DEFAULT 'pending'",
        "extraction_error": "TEXT",
        # Which report this file's articles belong to - see REPORT_DATE_SQL below.
        # Nullable on purpose: rows ingested before the rule existed stay NULL.
        "report_date": "TEXT",
        # Set only when claim_report_date_on_first_scan() moves report_date to a later day because the
        # file was first screened after its download day (PROJECT_LOG 4.109). All three stay NULL for a
        # file screened on the day it was downloaded.
        "report_date_original": "TEXT",
        "report_date_shifted_at": "TEXT",
        # Why the daily run held the file back from screening (e.g. a pdf_health_check SUSPECT verdict).
        "screening_hold_reason": "TEXT",
    },
    "extracted_pages": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
        "file_id": "INTEGER NOT NULL REFERENCES downloaded_files(id)",
        "page_number": "INTEGER NOT NULL",
        "raw_text": "TEXT NOT NULL",
        "extracted_at": "TEXT NOT NULL",
        # SHA-256 of the normalized page text, filled by screen.py (ensure_text_hashes); '' = page too short to
        # compare, NULL = not computed yet. Used for page-level duplicate detection (PROJECT_LOG 4.113).
        "text_hash": "TEXT",
        # Where raw_text came from: NULL = the PDF's own text layer, 'ocr' = written by the OCR stage (src/extraction/ocr.py,
        # added 2026-12-02). Informational; no pipeline step branches on it except the OCR stage's own candidate selection.
        "text_source": "TEXT",
    },
    "page_screening": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
        "file_id": "INTEGER NOT NULL REFERENCES downloaded_files(id)",
        "page_number": "INTEGER NOT NULL",
        "is_relevant": "INTEGER NOT NULL",
        "screening_reasoning": "TEXT NOT NULL",
        "screened_at": "TEXT NOT NULL",
        "model_used": "TEXT NOT NULL",
        "analysis_status": "TEXT NOT NULL DEFAULT 'pending'",
        # How a page was analyzed ('batch' | 'sync') and when; NULL for pages analyzed before these columns existed.
        "analysis_mode": "TEXT",
        "analyzed_at": "TEXT",
        # Why a page ended in a terminal state without articles ('refused': stop_reason=refusal), PROJECT_LOG 4.132.
        "analysis_note": "TEXT",
    },
    "articles": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
        "file_id": "INTEGER NOT NULL REFERENCES downloaded_files(id)",
        "page_number": "INTEGER NOT NULL",
        "newspaper": "TEXT NOT NULL",
        "language": "TEXT NOT NULL",
        "headline": "TEXT NOT NULL",
        "author": "TEXT NOT NULL",
        "region_topic": "TEXT NOT NULL",
        "stance_summary": "TEXT NOT NULL",
        "key_excerpt": "TEXT NOT NULL",
        "analyzed_at": "TEXT NOT NULL",
    },
    "article_countries": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
        "article_id": "INTEGER NOT NULL REFERENCES articles(id)",
        "country_code": "TEXT NOT NULL",
    },
    "article_conflict_zones": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
        "article_id": "INTEGER NOT NULL REFERENCES articles(id)",
        "conflict_zone": "TEXT NOT NULL",
    },
    "reports": {
        "report_date": "TEXT PRIMARY KEY",
        "sources_included": "TEXT NOT NULL",
        "created_at": "TEXT NOT NULL",
        # Set only when a report is rebuilt over an already-published date
        # (synthesize.py --force on a date that already has a report) - NULL
        # for a report that has only ever been built once. created_at is
        # preserved as the ORIGINAL publish timestamp across rebuilds;
        # updated_at tracks the latest rebuild. render.py shows a small
        # revision note only when the two fall on different calendar days -
        # a same-day rebuild is normal same-day operation (see CLAUDE.md),
        # not a retroactive revision worth flagging to readers.
        "updated_at": "TEXT",
    },
    "report_sections": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
        "report_date": "TEXT NOT NULL REFERENCES reports(report_date)",
        "topic_label_he": "TEXT NOT NULL",
        "topic_label_en": "TEXT NOT NULL",
        "comparison_text_he": "TEXT NOT NULL",
        "comparison_text_en": "TEXT NOT NULL",
        # German, added 2026-09-22 for the trilingual expansion. Nullable: existing rows are
        # backfilled by scripts/backfill_german_translation.py, not by this migration - a report
        # with NULL here simply predates the backfill, not a data error (same convention as
        # downloaded_files.report_date, see CLAUDE.md). Going forward Synthesize's Stage 2 writes
        # this directly (native generation from the source articles, same call as he/en) - see
        # CLAUDE.md "השלב הבא: תלת-לשוניות" for why German was added to Stage 2 only, not Stage 1.
        "topic_label_de": "TEXT",
        "comparison_text_de": "TEXT",
        "category": "TEXT NOT NULL DEFAULT 'other'",
        "created_at": "TEXT NOT NULL",
    },
    "report_section_articles": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
        "section_id": "INTEGER NOT NULL REFERENCES report_sections(id)",
        "article_id": "INTEGER NOT NULL REFERENCES articles(id)",
    },
    # One row per Anthropic API call that completed (PROJECT_LOG 4.107, action item 44): the only record
    # of what the pipeline spends. Written by record_api_usage() - never raises, never blocks a stage.
    # run_date is the local pipeline day the call was made on (not the report date it served).
    "api_usage": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
        "called_at": "TEXT NOT NULL",
        "run_date": "TEXT NOT NULL",
        "stage": "TEXT NOT NULL",
        "model": "TEXT NOT NULL",
        "input_tokens": "INTEGER NOT NULL",
        "output_tokens": "INTEGER NOT NULL",
        "cache_creation_tokens": "INTEGER NOT NULL DEFAULT 0",
        "cache_read_tokens": "INTEGER NOT NULL DEFAULT 0",
        "ref": "TEXT",
    },
    # One row per Message Batches API batch the pipeline submitted (screen.py with SCREEN_USE_BATCH on). Written the
    # moment the batch is created, BEFORE the wait begins, so a run that dies mid-wait leaves a record: the next run
    # finds the open batch, keeps following it and never submits (and pays for) the same pages twice.
    # request_ids is the JSON list of custom_ids it holds; status is submitted | collected | abandoned.
    "api_batches": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
        "batch_id": "TEXT NOT NULL",
        "stage": "TEXT NOT NULL",
        "model": "TEXT NOT NULL",
        "created_at": "TEXT NOT NULL",
        "run_date": "TEXT NOT NULL",
        "n_requests": "INTEGER NOT NULL",
        "request_ids": "TEXT NOT NULL",
        "status": "TEXT NOT NULL DEFAULT 'submitted'",
        "closed_at": "TEXT",
        "note": "TEXT",
    },
    # One row per biweekly reduce pass (the grouping step): what it was given, what it returned and whether it was
    # retried. The log tail and the checkpoints that the pipeline deletes after a success cannot answer "is the
    # missing/duplicated share drifting towards the retry threshold?" - this table can. Written by
    # record_biweekly_reduce_run(), which never raises. No unique key: a re-run of the same period adds a row.
    "biweekly_reduce_runs": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
        "recorded_at": "TEXT NOT NULL",
        "start_date": "TEXT",
        "end_date": "TEXT",
        "outcome": "TEXT NOT NULL",  # ok | truncated | empty
        "input_sections": "INTEGER NOT NULL",
        "input_groups": "INTEGER NOT NULL",
        "final_topics": "INTEGER NOT NULL",
        "missing_count": "INTEGER NOT NULL",
        "duplicated_count": "INTEGER NOT NULL",
        "problem_ratio": "REAL NOT NULL",
        "retry_threshold": "REAL NOT NULL",
        "retried": "INTEGER NOT NULL DEFAULT 0",
        "retry_used": "INTEGER NOT NULL DEFAULT 0",
        "input_tokens": "INTEGER NOT NULL",
        "output_tokens": "INTEGER NOT NULL",
        "stop_reason": "TEXT",
    },
    # Biweekly narrative-trends reports (promoted from the scripts/biweekly_stage{1,2}_dryrun.py
    # dry-run tooling to a real pipeline output - see CLAUDE.md for the full specification:
    # Thu-Wed 14-day cadence, >=5-distinct-day inclusion threshold, the three Stage-2 guards).
    # One row per closed 14-day period. end_date is the unique key (not an autoincrement id
    # used externally) because a period is fully identified by when it closes - matches
    # reports.report_date being the daily table's own natural key.
    "biweekly_periods": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
        "start_date": "TEXT NOT NULL",
        "end_date": "TEXT NOT NULL",
        "overview_he": "TEXT NOT NULL",
        "overview_en": "TEXT NOT NULL",
        "overview_de": "TEXT NOT NULL",
        "created_at": "TEXT NOT NULL",
    },
    "biweekly_topics": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
        "period_id": "INTEGER NOT NULL REFERENCES biweekly_periods(id)",
        "topic_label_he": "TEXT NOT NULL",
        "topic_label_en": "TEXT NOT NULL",
        "topic_label_de": "TEXT NOT NULL",
        "comparison_text_he": "TEXT NOT NULL",
        "comparison_text_en": "TEXT NOT NULL",
        "comparison_text_de": "TEXT NOT NULL",
        "n_distinct_days": "INTEGER NOT NULL",
        "n_sources": "INTEGER NOT NULL",
        # Display order within the period (by n_sources desc, same "zoom-out to
        # zoom-in" convention as section_coverage() for daily reports) - stored
        # rather than recomputed so render_biweekly.py and the hub's period-card
        # preview always agree on ordering without re-deriving it twice.
        "sort_order": "INTEGER NOT NULL",
    },
    # Links each biweekly topic back to the exact daily report_sections it was
    # built from - lets render_biweekly.py build "see the daily reports" deep
    # links (report_{date}_{lang}.html#section-{id}) per topic, and lets a
    # future audit re-derive dates_covered/distinct_sources straight from the
    # daily data instead of trusting a separately-stored copy.
    "biweekly_topic_sections": {
        "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
        "topic_id": "INTEGER NOT NULL REFERENCES biweekly_topics(id)",
        "section_id": "INTEGER NOT NULL REFERENCES report_sections(id)",
    },
}

TABLE_CONSTRAINTS: dict[str, list[str]] = {
    "downloaded_files": ["UNIQUE(channel, message_id)"],
    "extracted_pages": ["UNIQUE(file_id, page_number)"],
    "page_screening": ["UNIQUE(file_id, page_number)"],
    "report_section_articles": ["UNIQUE(section_id, article_id)"],
    "article_countries": ["UNIQUE(article_id, country_code)"],
    "article_conflict_zones": ["UNIQUE(article_id, conflict_zone)"],
    "biweekly_periods": ["UNIQUE(end_date)"],
    "api_batches": ["UNIQUE(batch_id)"],
    "biweekly_topic_sections": ["UNIQUE(topic_id, section_id)"],
}


def _create_table_sql(table: str) -> str:
    columns = [f"{name} {ddl}" for name, ddl in TABLE_COLUMNS[table].items()]
    columns += TABLE_CONSTRAINTS.get(table, [])
    return f"CREATE TABLE IF NOT EXISTS {table} (\n    " + ",\n    ".join(columns) + "\n)"


def _migrate_table(conn: sqlite3.Connection, table: str) -> None:
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    for column, ddl in TABLE_COLUMNS[table].items():
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def get_connection(db_path: Path = DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def record_api_usage(stage: str, model: str, usage, ref: str | None = None, db_path: Path | None = None) -> None:
    """Log one completed API call's token usage to api_usage. Deliberately swallows every error:
    accounting must never fail a screening/analysis/synthesis run. Opens its own short-lived
    connection (stage 2 calls run in parallel threads, and a shared sqlite3 connection must not be
    used across threads). Skipped when TRACKER_NO_USAGE_LOG is set (experiments, tests) or when
    `usage` has no real integer token counts (a mocked response)."""
    try:
        if os.environ.get("TRACKER_NO_USAGE_LOG"):
            return
        input_tokens = getattr(usage, "input_tokens", None)
        output_tokens = getattr(usage, "output_tokens", None)
        if not isinstance(input_tokens, int) or not isinstance(output_tokens, int):
            return
        cache_create = getattr(usage, "cache_creation_input_tokens", 0)
        cache_read = getattr(usage, "cache_read_input_tokens", 0)
        cache_create = cache_create if isinstance(cache_create, int) else 0
        cache_read = cache_read if isinstance(cache_read, int) else 0
        conn = sqlite3.connect(db_path or DB_PATH, timeout=5)
        try:
            conn.execute(
                "INSERT INTO api_usage (called_at, run_date, stage, model, input_tokens, output_tokens, "
                "cache_creation_tokens, cache_read_tokens, ref) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (datetime.now().astimezone().isoformat(timespec="seconds"), date_cls.today().isoformat(), stage,
                 model, input_tokens, output_tokens, cache_create, cache_read, ref),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - see docstring
        print(f"  (usage logging skipped: {exc!r})", file=sys.stderr)


# $ per million tokens (input, output) for the models the pipeline calls - Anthropic's pricing page
# (platform.claude.com/docs/en/about-claude/pricing, checked 2026-11-04). A 5-minute cache write costs 1.25x the
# input price and a cache read 0.1x. An estimate of the invoice, not a copy of it: the console is the source of truth.
API_PRICES_PER_MTOK = {
    "claude-sonnet-5": (2.00, 10.00),
    "claude-haiku-4-5-20251001": (1.00, 5.00),
}


# Message Batches API: "All usage is charged at 50 percent of the standard API prices"
# (platform.claude.com/docs/en/build-with-claude/batch-processing, Pricing). Batch calls are logged under the stage
# name + this suffix (e.g. "screen_batch"), so the cost code can tell them from regular calls without a new column.
BATCH_STAGE_SUFFIX = "_batch"
BATCH_PRICE_FACTOR = 0.5


def is_batch_stage(stage: str) -> bool:
    return stage.endswith(BATCH_STAGE_SUFFIX)


def usage_marker() -> str:
    """The moment a stage starts, in the same format record_api_usage() writes to api_usage.called_at."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int, cache_write: int, cache_read: int,
                      batch: bool = False) -> float | None:
    """None for a model without a known price (never guessed). `batch` applies the 50% Batches API price (the
    multipliers for cache writes/reads stack on top of it, per the pricing page)."""
    if model not in API_PRICES_PER_MTOK:
        return None
    price_in, price_out = API_PRICES_PER_MTOK[model]
    cost = (input_tokens * price_in + cache_write * price_in * 1.25 + cache_read * price_in * 0.10 + output_tokens * price_out) / 1e6
    return cost * BATCH_PRICE_FACTOR if batch else cost


def summarize_api_usage(since: str, stage_prefix: str = "", db_path: Path | None = None) -> dict:
    """Totals of the api_usage rows written at or after `since` (a usage_marker() value) for stages starting with
    `stage_prefix`: calls, the four token counts, the cache hit rate (cache reads out of every input token) and the
    estimated cost. Read-only."""
    conn = sqlite3.connect(db_path or DB_PATH, timeout=5)
    try:
        rows = conn.execute(
            "SELECT model, input_tokens, output_tokens, cache_creation_tokens, cache_read_tokens, stage FROM api_usage "
            "WHERE called_at >= ? AND stage LIKE ?",
            (since, stage_prefix + "%"),
        ).fetchall()
    finally:
        conn.close()
    total = {"calls": len(rows), "input": 0, "output": 0, "cache_write": 0, "cache_read": 0, "cost": 0.0, "unpriced": 0,
             "batch_calls": 0}
    for model, tokens_in, tokens_out, cache_write, cache_read, stage in rows:
        total["batch_calls"] += int(is_batch_stage(stage))
        total["input"] += tokens_in
        total["output"] += tokens_out
        total["cache_write"] += cache_write
        total["cache_read"] += cache_read
        cost = estimate_cost_usd(model, tokens_in, tokens_out, cache_write, cache_read, batch=is_batch_stage(stage))
        if cost is None:
            total["unpriced"] += 1
        else:
            total["cost"] += cost
    all_input = total["input"] + total["cache_write"] + total["cache_read"]
    total["cache_hit_rate"] = total["cache_read"] / all_input if all_input else 0.0
    return total


def format_usage_summary(label: str, total: dict) -> str:
    if not total["calls"]:
        return f"API usage ({label}): no calls"
    cost = f"${total['cost']:.2f}" + (f" (+{total['unpriced']} call(s) at an unknown price)" if total["unpriced"] else "")
    return (
        f"API usage ({label}): {total['calls']} calls | input {total['input']:,} | output {total['output']:,} | "
        f"cache write {total['cache_write']:,} | cache read {total['cache_read']:,} | "
        f"cache hit {total['cache_hit_rate']:.0%} of input tokens | est. {cost}"
        + (f" | batch: {total['batch_calls']} of {total['calls']} calls at 50% price" if total.get("batch_calls") else "")
    )


def print_usage_summary(label: str, since: str, stage_prefix: str = "") -> None:
    """One line at the end of a stage: what its API calls cost and how much of the input came from the prompt cache.
    Like record_api_usage(), never raises and never changes what a stage does."""
    try:
        print(format_usage_summary(label, summarize_api_usage(since, stage_prefix)))
    except Exception as exc:  # noqa: BLE001 - see docstring
        print(f"  (usage summary skipped: {exc!r})", file=sys.stderr)


def record_biweekly_reduce_run(db_path: Path | None = None, **fields) -> None:
    """Persist one reduce pass's summary (see the biweekly_reduce_runs table). Same contract as record_api_usage():
    never raises, never blocks the run, skipped when TRACKER_NO_USAGE_LOG is set (experiments, tests)."""
    try:
        if os.environ.get("TRACKER_NO_USAGE_LOG"):
            return
        columns = [c for c in TABLE_COLUMNS["biweekly_reduce_runs"] if c not in ("id", "recorded_at")]
        unknown = set(fields) - set(columns)
        if unknown:
            raise ValueError(f"unknown biweekly_reduce_runs field(s): {sorted(unknown)}")
        values = [fields.get(c) for c in columns]
        conn = sqlite3.connect(db_path or DB_PATH, timeout=5)
        try:
            conn.execute(
                f"INSERT INTO biweekly_reduce_runs (recorded_at, {', '.join(columns)}) "
                f"VALUES (?, {', '.join('?' * len(columns))})",
                [datetime.now().astimezone().isoformat(timespec="seconds"), *values],
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - see docstring
        print(f"  (reduce summary logging skipped: {exc!r})", file=sys.stderr)


def init_db(conn: sqlite3.Connection) -> None:
    for table in TABLE_COLUMNS:
        conn.execute(_create_table_sql(table))
        _migrate_table(conn, table)
    conn.commit()


def is_downloaded(conn: sqlite3.Connection, channel: str, message_id: int) -> bool:
    cursor = conn.execute(
        "SELECT 1 FROM downloaded_files WHERE channel = ? AND message_id = ?",
        (channel, message_id),
    )
    return cursor.fetchone() is not None


# A file's articles belong to the report of the local calendar day on which the
# pipeline downloaded the file - not to its Telegram upload time (published_at)
# and not to a date parsed from its name. published_at drifts from the coverage
# day (weekly issues, weekend editions, supplements), which left articles that
# were analyzed and paid for out of every report (see CLAUDE.md, PROJECT_LOG
# 4.43). Rows ingested before this rule have report_date NULL and keep their
# legacy meaning, date(published_at), so every existing report regenerates
# exactly as before. Queries that select "the articles of report day X" must use
# this expression (with downloaded_files aliased as df), never date(published_at).
REPORT_DATE_SQL = "COALESCE(df.report_date, date(df.published_at))"


# Local hour before which a download is presumed to be spillover from the
# previous day's edition, not a genuinely-new same-day post - see
# report_date_for_download()'s docstring and PROJECT_LOG for the two real
# occurrences (2026-09-21/22 and 2026-09-29/30) that motivated this. 3 is not
# arbitrary: every real early-morning download observed so far (both
# incidents, 16 rows total) has landed well before it (00:27-01:03 local),
# and it matches the boundary CLAUDE.md was already informally tracking
# ("0/168 downloads had fallen 00:00-03:00 local") before this was a real rule.
REPORT_DATE_CUTOFF_HOUR = 3

_MONTH_NAMES = [
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
]
_MONTH_NUMBER = {name: i + 1 for i, name in enumerate(_MONTH_NAMES)}
_MONTH_PATTERN = "|".join(_MONTH_NAMES)

# Two filename date conventions actually observed across MVP sources (see
# PROJECT_LOG for the full 16-row sanity check this was validated against):
#   "..._DDMM.pdf"                  e.g. "USA Today_2909.pdf" -> day=29, month=09
#   "...DD Month YYYY..." (comma optional, extra whitespace tolerated)
#                                   e.g. "Die Welt - 29 September 2026.pdf"
#   "...Month DD, YYYY..." (comma optional)
#                                   e.g. "The Washington Post - September 29, 2026.pdf"
_SUFFIX_DDMM_RE = re.compile(r"_(\d{2})(\d{2})\.pdf$", re.IGNORECASE)
_DAY_MONTH_YEAR_RE = re.compile(r"(\d{1,2})\s+(" + _MONTH_PATTERN + r")\s+(\d{4})", re.IGNORECASE)
_MONTH_DAY_YEAR_RE = re.compile(r"(" + _MONTH_PATTERN + r")\s+(\d{1,2}),?\s+(\d{4})", re.IGNORECASE)


def _filename_date_hint(file_name: str) -> date_cls | None:
    """Best-effort day+month (+year, when the filename has one) extracted from
    a file name, or None if neither known convention matches. Deliberately
    narrow - this is NOT a general filename-to-date parser (that approach was
    already rejected as the *primary* report-date rule, see CLAUDE.md action
    item 29: filenames are too inconsistent across sources to carry that
    weight). It exists only to break the tie inside the cutoff-hour window
    below, where the two candidate days are already known - never called
    anywhere else."""
    m = _SUFFIX_DDMM_RE.search(file_name)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        return day, month, None
    m = _DAY_MONTH_YEAR_RE.search(file_name)
    if m:
        day, month, year = int(m.group(1)), _MONTH_NUMBER[m.group(2).lower()], int(m.group(3))
        return day, month, year
    m = _MONTH_DAY_YEAR_RE.search(file_name)
    if m:
        month, day, year = _MONTH_NUMBER[m.group(1).lower()], int(m.group(2)), int(m.group(3))
        return day, month, year
    return None


def report_date_for_download(downloaded_at: str, tz: tzinfo | None = None, file_name: str | None = None) -> str:
    """Calendar day of an ISO-8601 download timestamp in `tz` (default: the system's local timezone).

    `tz` exists so tests can pin a timezone instead of depending on the machine they run on.

    Before REPORT_DATE_CUTOFF_HOUR local time, the download is presumed to be
    spillover from the previous day's edition rather than a genuinely-new
    same-day post (see PROJECT_LOG for the two real incidents this rule
    answers) - UNLESS `file_name` carries an explicit date that names the
    *actual* download day itself, in which case the shift is suppressed (e.g.
    "USA Today Sports Weekly_3009.pdf" downloaded at 00:29 local on the 30th
    genuinely is the 30th's edition, not 29th spillover - a real case from the
    2026-09-30 incident). If the filename names neither candidate day, or
    can't be parsed by either known convention, this falls back to the plain
    cutoff-shift - the safe default the two real incidents both needed.
    """
    local_dt = datetime.fromisoformat(downloaded_at).astimezone(tz)
    if local_dt.hour >= REPORT_DATE_CUTOFF_HOUR:
        return local_dt.date().isoformat()

    actual_day = local_dt.date()
    previous_day = actual_day - timedelta(days=1)
    hint = _filename_date_hint(file_name) if file_name else None
    if hint is not None:
        day, month, year = hint
        for candidate in (actual_day, previous_day):
            if candidate.day == day and candidate.month == month and (year is None or candidate.year == year):
                return candidate.isoformat()
    return previous_day.isoformat()


def mark_downloaded(
    conn: sqlite3.Connection,
    channel: str,
    message_id: int,
    file_name: str,
    newspaper: str,
    published_at: str,
    downloaded_at: str,
    local_path: str,
) -> None:
    conn.execute(
        """
        INSERT INTO downloaded_files
            (channel, message_id, file_name, newspaper, published_at, downloaded_at, local_path, report_date)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            channel,
            message_id,
            file_name,
            newspaper,
            published_at,
            downloaded_at,
            local_path,
            report_date_for_download(downloaded_at, file_name=file_name),
        ),
    )
    conn.commit()


def get_latest_published_at(conn: sqlite3.Connection) -> str | None:
    cursor = conn.execute("SELECT MAX(published_at) AS latest FROM downloaded_files")
    row = cursor.fetchone()
    return row["latest"] if row else None


def get_pending_extraction_files(conn: sqlite3.Connection):
    cursor = conn.execute(
        "SELECT id, file_name, local_path FROM downloaded_files WHERE extraction_status = 'pending'"
    )
    return cursor.fetchall()


def is_lock_error(exc: BaseException) -> bool:
    """True for sqlite3's 'database is locked' / 'database table is locked' / 'database is busy' errors."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def commit_with_retry(conn: sqlite3.Connection, waits=(5, 15, 30), log=None, sleep=time.sleep) -> None:
    """conn.commit(), tried again after each wait in `waits` (seconds) when the DB is locked by another process.

    A failed COMMIT leaves the transaction open, so asking again is safe. Any other error, and a lock that is still there after
    the last wait, is raised unchanged. `log(message)` is called before each wait (default: a line on stderr).
    Added 2026-11-23 after the extract of The Daily Telegraph on 2026-11-21 failed with 'database is locked'."""
    log = log or (lambda m: print(m, file=sys.stderr, flush=True))
    for attempt, wait in enumerate((*waits, None), start=1):
        try:
            conn.commit()
            return
        except sqlite3.OperationalError as exc:
            if not is_lock_error(exc) or wait is None:
                raise
            log(f"commit blocked ({exc}); attempt {attempt} of {len(waits) + 1}, waiting {wait} s")
            sleep(wait)


def set_extraction_result(
    conn: sqlite3.Connection,
    file_id: int,
    status: str,
    error: str | None = None,
) -> None:
    conn.execute(
        "UPDATE downloaded_files SET extraction_status = ?, extraction_error = ? WHERE id = ?",
        (status, error, file_id),
    )
    commit_with_retry(conn)


def insert_extracted_page(
    conn: sqlite3.Connection,
    file_id: int,
    page_number: int,
    raw_text: str,
    extracted_at: str,
    commit: bool = True,
) -> None:
    """commit=False leaves the row in the caller's transaction (extract.py inserts every page of a file and commits once, with the
    file's status, so a file that fails or is killed halfway leaves no partial rows - a rerun would hit UNIQUE(file_id, page_number))."""
    conn.execute(
        """
        INSERT INTO extracted_pages (file_id, page_number, raw_text, extracted_at)
        VALUES (?, ?, ?, ?)
        """,
        (file_id, page_number, raw_text, extracted_at),
    )
    if commit:
        conn.commit()


def insert_api_batch(conn: sqlite3.Connection, batch_id: str, stage: str, model: str, request_ids: list[str]) -> None:
    """Commits immediately: this row is the crash-safety record of a batch that is now running (and billing)."""
    import json
    conn.execute(
        "INSERT INTO api_batches (batch_id, stage, model, created_at, run_date, n_requests, request_ids) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (batch_id, stage, model, datetime.now(timezone.utc).isoformat(), date_cls.today().isoformat(),
         len(request_ids), json.dumps(request_ids)),
    )
    conn.commit()


def get_open_api_batches(conn: sqlite3.Connection, stage: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM api_batches WHERE stage = ? AND status = 'submitted' ORDER BY id", (stage,)
    ).fetchall()


def close_api_batch(conn: sqlite3.Connection, batch_id: str, status: str, note: str | None = None) -> None:
    conn.execute(
        "UPDATE api_batches SET status = ?, closed_at = ?, note = ? WHERE batch_id = ?",
        (status, datetime.now(timezone.utc).isoformat(), note, batch_id),
    )
    conn.commit()


def get_unscreened_pages(conn: sqlite3.Connection, file_name_contains: str | None = None):
    query = """
        SELECT ep.file_id, ep.page_number, ep.raw_text
        FROM extracted_pages ep
        JOIN downloaded_files df ON df.id = ep.file_id
        LEFT JOIN page_screening ps ON ps.file_id = ep.file_id AND ps.page_number = ep.page_number
        WHERE ps.id IS NULL
    """
    params: tuple = ()
    if file_name_contains is not None:
        query += " AND df.file_name LIKE ?"
        params = (f"%{file_name_contains}%",)
    query += " ORDER BY ep.file_id, ep.page_number"
    return conn.execute(query, params).fetchall()


def insert_page_screening(
    conn: sqlite3.Connection,
    file_id: int,
    page_number: int,
    is_relevant: bool,
    reasoning: str,
    screened_at: str,
    model_used: str,
    analysis_status: str = "pending",
) -> None:
    """`analysis_status` is 'pending' for a page analyze.py should pick up; screen.py passes 'skipped_duplicate' for a
    relevant page whose text was already screened (and queued for analysis) elsewhere - analyze.py only reads 'pending'."""
    conn.execute(
        """
        INSERT INTO page_screening
            (file_id, page_number, is_relevant, screening_reasoning, screened_at, model_used, analysis_status)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (file_id, page_number, int(is_relevant), reasoning, screened_at, model_used, analysis_status),
    )
    conn.commit()


def get_pages_pending_analysis(conn: sqlite3.Connection, file_id: int | None = None):
    query = """
        SELECT ps.file_id, ps.page_number, ep.raw_text, df.newspaper
        FROM page_screening ps
        JOIN extracted_pages ep ON ep.file_id = ps.file_id AND ep.page_number = ps.page_number
        JOIN downloaded_files df ON df.id = ps.file_id
        WHERE ps.is_relevant = 1 AND ps.analysis_status = 'pending'
    """
    params: tuple = ()
    if file_id is not None:
        query += " AND ps.file_id = ?"
        params = (file_id,)
    query += " ORDER BY ps.file_id, ps.page_number"
    return conn.execute(query, params).fetchall()


def set_analysis_status(conn: sqlite3.Connection, file_id: int, page_number: int, status: str, commit: bool = True,
                        mode: str | None = None, analyzed_at: str | None = None, note: str | None = None) -> None:
    """`mode` ('batch' | 'sync') and `analyzed_at` are written together with the status when given; a call without them
    (the screen's 'skipped_duplicate') leaves both columns untouched."""
    if note is not None:
        conn.execute(
            "UPDATE page_screening SET analysis_status = ?, analysis_mode = ?, analyzed_at = ?, analysis_note = ? "
            "WHERE file_id = ? AND page_number = ?",
            (status, mode, analyzed_at, note, file_id, page_number),
        )
    elif mode is None and analyzed_at is None:
        conn.execute(
            "UPDATE page_screening SET analysis_status = ? WHERE file_id = ? AND page_number = ?",
            (status, file_id, page_number),
        )
    else:
        conn.execute(
            "UPDATE page_screening SET analysis_status = ?, analysis_mode = ?, analyzed_at = ? "
            "WHERE file_id = ? AND page_number = ?",
            (status, mode, analyzed_at, file_id, page_number),
        )
    if commit:
        conn.commit()


def analysis_mode_summary(conn: sqlite3.Connection, since_date: str | None = None) -> list[dict]:
    """Per report date and analysis mode ('batch' | 'sync' | None = analyzed before the column existed): completed
    pages, articles, and country tags per article split into the FIRST tag of an article (primary: the model lists
    its most central country first; stored in that order) and all the others (secondary). Read-only. Newest first."""
    date_filter = f"AND {REPORT_DATE_SQL} >= ?" if since_date else ""
    params = (since_date,) if since_date else ()
    # A database that init_db() has not touched since the column was added reads every page as legacy (mode NULL).
    has_mode = any(row[1] == "analysis_mode" for row in conn.execute("PRAGMA table_info(page_screening)"))
    mode_col = "ps.analysis_mode" if has_mode else "NULL"
    pages = conn.execute(
        f"""SELECT {REPORT_DATE_SQL} AS report_date, {mode_col} AS mode, COUNT(*) AS pages
            FROM page_screening ps JOIN downloaded_files df ON df.id = ps.file_id
            WHERE ps.analysis_status = 'completed' {date_filter}
            GROUP BY 1, 2""", params).fetchall()
    articles = conn.execute(
        f"""SELECT {REPORT_DATE_SQL} AS report_date, {mode_col} AS mode, COUNT(*) AS articles,
                   SUM(CASE WHEN t.n >= 1 THEN 1 ELSE 0 END) AS primary_tags,
                   SUM(CASE WHEN t.n >= 1 THEN t.n - 1 ELSE 0 END) AS secondary_tags
            FROM articles a
            JOIN downloaded_files df ON df.id = a.file_id
            JOIN page_screening ps ON ps.file_id = a.file_id AND ps.page_number = a.page_number
            LEFT JOIN (SELECT article_id, COUNT(*) AS n FROM article_countries GROUP BY article_id) t ON t.article_id = a.id
            WHERE 1 = 1 {date_filter}
            GROUP BY 1, 2""", params).fetchall()
    merged: dict = {}
    for r in pages:
        merged[(r[0], r[1])] = {"report_date": r[0], "mode": r[1], "pages": r[2],
                                "articles": 0, "primary_tags": 0, "secondary_tags": 0}
    for r in articles:
        row = merged.setdefault((r[0], r[1]), {"report_date": r[0], "mode": r[1], "pages": 0})
        row.update(articles=r[2], primary_tags=r[3] or 0, secondary_tags=r[4] or 0)
    out = []
    for row in merged.values():
        n = row["articles"]
        row["primary_per_article"] = round(row["primary_tags"] / n, 3) if n else None
        row["secondary_per_article"] = round(row["secondary_tags"] / n, 3) if n else None
        row["tags_per_article"] = round((row["primary_tags"] + row["secondary_tags"]) / n, 3) if n else None
        out.append(row)
    return sorted(out, key=lambda r: (r["report_date"] or "", r["mode"] or ""), reverse=True)


def insert_article(
    conn: sqlite3.Connection,
    file_id: int,
    page_number: int,
    newspaper: str,
    language: str,
    headline: str,
    author: str,
    region_topic: str,
    stance_summary: str,
    key_excerpt: str,
    analyzed_at: str,
    commit: bool = True,
) -> int:
    cursor = conn.execute(
        """
        INSERT INTO articles
            (file_id, page_number, newspaper, language, headline, author,
             region_topic, stance_summary, key_excerpt, analyzed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            file_id,
            page_number,
            newspaper,
            language,
            headline,
            author,
            region_topic,
            stance_summary,
            key_excerpt,
            analyzed_at,
        ),
    )
    if commit:
        conn.commit()
    return cursor.lastrowid


def get_articles_for_date(conn: sqlite3.Connection, report_date: str):
    query = f"""
        SELECT a.id, a.newspaper, a.headline, a.region_topic, a.stance_summary, a.key_excerpt, a.author
        FROM articles a
        JOIN downloaded_files df ON df.id = a.file_id
        WHERE {REPORT_DATE_SQL} = ?
        ORDER BY a.newspaper, a.id
    """
    return conn.execute(query, (report_date,)).fetchall()


def get_sources_for_date(conn: sqlite3.Connection, report_date: str) -> list[str]:
    query = f"""
        SELECT DISTINCT df.newspaper
        FROM downloaded_files df
        JOIN articles a ON a.file_id = df.id
        WHERE {REPORT_DATE_SQL} = ?
        ORDER BY df.newspaper
    """
    return [row["newspaper"] for row in conn.execute(query, (report_date,)).fetchall()]


def report_exists(conn: sqlite3.Connection, report_date: str) -> bool:
    """True only for a COMPLETE report: a `reports` row with at least one
    section. A header row with no sections is the leftover of a write that was
    interrupted (see synthesize.py's single-transaction write) and must not
    make later runs skip the date forever."""
    cursor = conn.execute(
        """
        SELECT 1 FROM reports r
        WHERE r.report_date = ?
          AND EXISTS (SELECT 1 FROM report_sections s WHERE s.report_date = r.report_date)
        """,
        (report_date,),
    )
    return cursor.fetchone() is not None


def report_row_exists(conn: sqlite3.Connection, report_date: str) -> bool:
    """Raw presence of the `reports` header row, with or without sections."""
    return conn.execute("SELECT 1 FROM reports WHERE report_date = ?", (report_date,)).fetchone() is not None


def record_screening_hold(conn: sqlite3.Connection, file_id: int, reason: str) -> None:
    """Remember why a file was kept out of screening, so the report-date shift log can say so later."""
    conn.execute("UPDATE downloaded_files SET screening_hold_reason = ? WHERE id = ?", (reason, file_id))
    conn.commit()


def claim_report_date_on_first_scan(
    conn: sqlite3.Connection, file_id: int, now: str | None = None, tz: tzinfo | None = None
) -> dict | None:
    """Narrow exception to the download-day rule (PROJECT_LOG 4.109): a file whose first screening happens on a
    later processing day than its report_date joins the report of that processing day, not the already
    published report of its download day.

    Call right before the first page_screening row of a file is written. It does nothing when the file
    already has a screening row (so the date is claimed once and never drifts, even after an interrupted
    run) or when the processing day is not later than the current report_date. The processing day uses the
    same REPORT_DATE_CUTOFF_HOUR rule as downloads, so a run that crosses midnight does not move the files
    it downloaded itself. Never reopens a published report; the file simply lands in a later one.

    Returns None when nothing changed, else {"file_id", "newspaper", "file_name", "original", "new",
    "downloaded_at", "hold_reason"}.
    """
    if conn.execute("SELECT 1 FROM page_screening WHERE file_id = ? LIMIT 1", (file_id,)).fetchone():
        return None
    row = conn.execute(
        "SELECT newspaper, file_name, downloaded_at, screening_hold_reason, "
        "COALESCE(report_date, date(published_at)) AS current_day FROM downloaded_files WHERE id = ?",
        (file_id,),
    ).fetchone()
    if row is None:
        return None
    stamp = now or datetime.now(timezone.utc).isoformat()
    processing_day = report_date_for_download(stamp, tz)
    if processing_day <= row["current_day"]:
        return None
    conn.execute(
        "UPDATE downloaded_files SET report_date = ?, report_date_original = ?, report_date_shifted_at = ? WHERE id = ?",
        (processing_day, row["current_day"], stamp, file_id),
    )
    conn.commit()
    return {
        "file_id": file_id,
        "newspaper": row["newspaper"],
        "file_name": row["file_name"],
        "original": row["current_day"],
        "new": processing_day,
        "downloaded_at": row["downloaded_at"],
        "hold_reason": row["screening_hold_reason"],
    }


def get_report_date_shifts(conn: sqlite3.Connection, report_day: str) -> list[sqlite3.Row]:
    """Files that claim_report_date_on_first_scan() moved onto `report_day`."""
    return conn.execute(
        "SELECT id, newspaper, file_name, downloaded_at, report_date_original, report_date, screening_hold_reason "
        "FROM downloaded_files WHERE report_date = ? AND report_date_original IS NOT NULL ORDER BY id",
        (report_day,),
    ).fetchall()


def count_articles_for_date(conn: sqlite3.Connection, report_date: str) -> int:
    return len(get_articles_for_date(conn, report_date))


def get_report_dates_in_range(conn: sqlite3.Connection, start_date: str, end_date: str) -> set[str]:
    cursor = conn.execute(
        "SELECT report_date FROM reports WHERE report_date BETWEEN ? AND ?", (start_date, end_date)
    )
    return {row[0] for row in cursor.fetchall()}


def delete_report(conn: sqlite3.Connection, report_date: str) -> None:
    conn.execute(
        """
        DELETE FROM report_section_articles
        WHERE section_id IN (SELECT id FROM report_sections WHERE report_date = ?)
        """,
        (report_date,),
    )
    conn.execute("DELETE FROM report_sections WHERE report_date = ?", (report_date,))
    conn.execute("DELETE FROM reports WHERE report_date = ?", (report_date,))
    conn.commit()


def insert_report(
    conn: sqlite3.Connection,
    report_date: str,
    sources_included: str,
    created_at: str,
    updated_at: str | None = None,
    commit: bool = True,
) -> None:
    conn.execute(
        "INSERT INTO reports (report_date, sources_included, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (report_date, sources_included, created_at, updated_at),
    )
    if commit:
        conn.commit()


def insert_report_section(
    conn: sqlite3.Connection,
    report_date: str,
    topic_label_he: str,
    topic_label_en: str,
    comparison_text_he: str,
    comparison_text_en: str,
    category: str,
    created_at: str,
    topic_label_de: str,
    comparison_text_de: str,
    commit: bool = True,
) -> int:
    cursor = conn.execute(
        """
        INSERT INTO report_sections
            (report_date, topic_label_he, topic_label_en, comparison_text_he, comparison_text_en, category,
             created_at, topic_label_de, comparison_text_de)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (report_date, topic_label_he, topic_label_en, comparison_text_he, comparison_text_en, category, created_at,
         topic_label_de, comparison_text_de),
    )
    if commit:
        conn.commit()
    return cursor.lastrowid


def link_section_article(conn: sqlite3.Connection, section_id: int, article_id: int, commit: bool = True) -> None:
    conn.execute(
        "INSERT INTO report_section_articles (section_id, article_id) VALUES (?, ?)",
        (section_id, article_id),
    )
    if commit:
        conn.commit()


def get_report(conn: sqlite3.Connection, report_date: str):
    return conn.execute(
        "SELECT report_date, sources_included, created_at, updated_at FROM reports WHERE report_date = ?",
        (report_date,),
    ).fetchone()


def get_all_reports(conn: sqlite3.Connection):
    return conn.execute(
        "SELECT report_date, sources_included FROM reports ORDER BY report_date DESC"
    ).fetchall()


def get_report_sections_for_date(conn: sqlite3.Connection, report_date: str):
    return conn.execute(
        """
        SELECT id, topic_label_he, topic_label_en, topic_label_de,
               comparison_text_he, comparison_text_en, comparison_text_de, category
        FROM report_sections
        WHERE report_date = ?
        ORDER BY id
        """,
        (report_date,),
    ).fetchall()


def get_section_articles(conn: sqlite3.Connection, section_id: int):
    return conn.execute(
        """
        SELECT DISTINCT a.newspaper
        FROM articles a
        JOIN report_section_articles rsa ON rsa.article_id = a.id
        WHERE rsa.section_id = ?
        ORDER BY a.newspaper
        """,
        (section_id,),
    ).fetchall()


def get_section_citations(conn: sqlite3.Connection, section_id: int):
    return conn.execute(
        """
        SELECT a.newspaper, a.page_number, a.headline, date(df.published_at) AS published_date
        FROM articles a
        JOIN report_section_articles rsa ON rsa.article_id = a.id
        JOIN downloaded_files df ON df.id = a.file_id
        WHERE rsa.section_id = ?
        ORDER BY a.newspaper, a.page_number
        """,
        (section_id,),
    ).fetchall()


def insert_article_countries(conn: sqlite3.Connection, article_id: int, country_codes: list[str], commit: bool = True) -> None:
    for code in country_codes:
        conn.execute(
            "INSERT OR IGNORE INTO article_countries (article_id, country_code) VALUES (?, ?)",
            (article_id, code),
        )
    if commit:
        conn.commit()


def insert_article_conflict_zones(conn: sqlite3.Connection, article_id: int, conflict_zones: list[str], commit: bool = True) -> None:
    for zone in conflict_zones:
        conn.execute(
            "INSERT OR IGNORE INTO article_conflict_zones (article_id, conflict_zone) VALUES (?, ?)",
            (article_id, zone),
        )
    if commit:
        conn.commit()


def get_countries_for_article(conn: sqlite3.Connection, article_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT country_code FROM article_countries WHERE article_id = ? ORDER BY country_code",
        (article_id,),
    ).fetchall()
    return [r["country_code"] for r in rows]


def get_conflict_zones_for_article(conn: sqlite3.Connection, article_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT conflict_zone FROM article_conflict_zones WHERE article_id = ? ORDER BY conflict_zone",
        (article_id,),
    ).fetchall()
    return [r["conflict_zone"] for r in rows]


def get_geo_tags_for_section(conn: sqlite3.Connection, section_id: int) -> dict:
    countries = conn.execute(
        """
        SELECT DISTINCT ac.country_code
        FROM report_section_articles rsa
        JOIN article_countries ac ON ac.article_id = rsa.article_id
        WHERE rsa.section_id = ?
        ORDER BY ac.country_code
        """,
        (section_id,),
    ).fetchall()
    zones = conn.execute(
        """
        SELECT DISTINCT acz.conflict_zone
        FROM report_section_articles rsa
        JOIN article_conflict_zones acz ON acz.article_id = rsa.article_id
        WHERE rsa.section_id = ?
        ORDER BY acz.conflict_zone
        """,
        (section_id,),
    ).fetchall()
    return {
        "countries": [r["country_code"] for r in countries],
        "conflict_zones": [r["conflict_zone"] for r in zones],
    }


def get_articles_without_geo_tags(conn: sqlite3.Connection, report_date: str | None = None):
    query = """
        SELECT a.id, a.headline, a.region_topic, a.stance_summary
        FROM articles a
        LEFT JOIN article_countries ac ON ac.article_id = a.id
        LEFT JOIN article_conflict_zones acz ON acz.article_id = a.id
    """
    conditions = ["ac.id IS NULL", "acz.id IS NULL"]
    params: list = []
    if report_date is not None:
        query += " JOIN downloaded_files df ON df.id = a.file_id"
        conditions.append(f"{REPORT_DATE_SQL} = ?")
        params.append(report_date)
    query += " WHERE " + " AND ".join(conditions) + " ORDER BY a.id"
    return conn.execute(query, params).fetchall()


# --- Biweekly narrative-trends reports (src/reporting/synthesize_biweekly.py /
# render_biweekly.py) - same insert/lookup-helper convention as the daily
# reports/report_sections helpers above, see CLAUDE.md for the full spec.

def biweekly_period_exists(conn: sqlite3.Connection, end_date: str) -> bool:
    cursor = conn.execute("SELECT 1 FROM biweekly_periods WHERE end_date = ?", (end_date,))
    return cursor.fetchone() is not None


def delete_biweekly_period(conn: sqlite3.Connection, end_date: str, commit: bool = True) -> None:
    """`commit=False` (here and on the three insert helpers below) lets a caller
    group a whole period's writes into ONE transaction and commit once at the
    end - see synthesize_biweekly.write_period_to_db() for why that matters."""
    conn.execute(
        """
        DELETE FROM biweekly_topic_sections
        WHERE topic_id IN (
            SELECT bt.id FROM biweekly_topics bt
            JOIN biweekly_periods bp ON bp.id = bt.period_id
            WHERE bp.end_date = ?
        )
        """,
        (end_date,),
    )
    conn.execute(
        """
        DELETE FROM biweekly_topics
        WHERE period_id IN (SELECT id FROM biweekly_periods WHERE end_date = ?)
        """,
        (end_date,),
    )
    conn.execute("DELETE FROM biweekly_periods WHERE end_date = ?", (end_date,))
    if commit:
        conn.commit()


def insert_biweekly_period(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    overview_he: str,
    overview_en: str,
    overview_de: str,
    created_at: str,
    commit: bool = True,
) -> int:
    cursor = conn.execute(
        """
        INSERT INTO biweekly_periods (start_date, end_date, overview_he, overview_en, overview_de, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (start_date, end_date, overview_he, overview_en, overview_de, created_at),
    )
    if commit:
        conn.commit()
    return cursor.lastrowid


def insert_biweekly_topic(
    conn: sqlite3.Connection,
    period_id: int,
    topic_label_he: str,
    topic_label_en: str,
    topic_label_de: str,
    comparison_text_he: str,
    comparison_text_en: str,
    comparison_text_de: str,
    n_distinct_days: int,
    n_sources: int,
    sort_order: int,
    commit: bool = True,
) -> int:
    cursor = conn.execute(
        """
        INSERT INTO biweekly_topics (
            period_id, topic_label_he, topic_label_en, topic_label_de,
            comparison_text_he, comparison_text_en, comparison_text_de,
            n_distinct_days, n_sources, sort_order
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            period_id, topic_label_he, topic_label_en, topic_label_de,
            comparison_text_he, comparison_text_en, comparison_text_de,
            n_distinct_days, n_sources, sort_order,
        ),
    )
    if commit:
        conn.commit()
    return cursor.lastrowid


def link_biweekly_topic_section(
    conn: sqlite3.Connection, topic_id: int, section_id: int, commit: bool = True
) -> None:
    conn.execute(
        "INSERT INTO biweekly_topic_sections (topic_id, section_id) VALUES (?, ?)",
        (topic_id, section_id),
    )
    if commit:
        conn.commit()


def get_all_biweekly_periods(conn: sqlite3.Connection):
    """Newest-first, for the hub page's period index."""
    return conn.execute(
        "SELECT id, start_date, end_date, overview_he, overview_en, overview_de, created_at "
        "FROM biweekly_periods ORDER BY end_date DESC"
    ).fetchall()


def get_biweekly_period(conn: sqlite3.Connection, end_date: str):
    return conn.execute(
        "SELECT id, start_date, end_date, overview_he, overview_en, overview_de, created_at "
        "FROM biweekly_periods WHERE end_date = ?",
        (end_date,),
    ).fetchone()


def get_biweekly_topics_for_period(conn: sqlite3.Connection, period_id: int):
    """Ordered by sort_order (n_sources desc, decided once at write time)."""
    return conn.execute(
        """
        SELECT id, topic_label_he, topic_label_en, topic_label_de,
               comparison_text_he, comparison_text_en, comparison_text_de,
               n_distinct_days, n_sources, sort_order
        FROM biweekly_topics WHERE period_id = ? ORDER BY sort_order
        """,
        (period_id,),
    ).fetchall()


def get_dates_and_sources_for_biweekly_topic(conn: sqlite3.Connection, topic_id: int):
    """One row per contributing daily report_sections row (id, report_date),
    for building the "see the daily reports" deep links - plus the distinct
    newspaper sources across all of them, for the topic's byline."""
    dates = conn.execute(
        """
        SELECT rs.id AS section_id, rs.report_date
        FROM biweekly_topic_sections bts
        JOIN report_sections rs ON rs.id = bts.section_id
        WHERE bts.topic_id = ?
        ORDER BY rs.report_date
        """,
        (topic_id,),
    ).fetchall()
    sources = conn.execute(
        """
        SELECT DISTINCT a.newspaper
        FROM biweekly_topic_sections bts
        JOIN report_section_articles rsa ON rsa.section_id = bts.section_id
        JOIN articles a ON a.id = rsa.article_id
        WHERE bts.topic_id = ?
        ORDER BY a.newspaper
        """,
        (topic_id,),
    ).fetchall()
    return dates, [r["newspaper"] for r in sources]
