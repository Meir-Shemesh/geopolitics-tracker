"""Thin-day marker (thin_day/PLAN.md v2): a report built from far fewer newspapers than usual for its weekday.

readable(date)  = number of newspapers in reports.sources_included (the newspapers that contributed at least one article).
expected(date)  = median readable of the previous 8 same-weekday report dates that are NOT thin themselves
                  (a thin date never enters the baseline, so a long thin stretch cannot lower its own bar).
                  Needs at least MIN_BASELINE such dates; with fewer, no flag is computed.
thin            = readable / expected < THIN_RATIO.

Manual reset: automation_state/thin_baseline_reset.txt holds one date (YYYY-MM-DD); baseline dates before it are ignored,
so after a permanent change in the channel the owner can declare the new normal. Created and removed by hand, never by code.

Mode "warn" shows a banner on the report page and PDF; "off" disables it. No hold logic here (HOLD is a separate step).
Pure functions plus one read-only DB helper; render.py calls thin_day_status() when it renders a date.
"""

import json
import statistics
from datetime import date as date_cls
from pathlib import Path

THIN_DAY_MODE = "warn"  # "warn" = banner on; "off" = no banner (rollback without a code revert)
THIN_RATIO = 0.5
BASELINE_SAME_WEEKDAYS = 8
MIN_BASELINE = 3

ROOT = Path(__file__).resolve().parents[2]
RESET_FILE = ROOT / "automation_state" / "thin_baseline_reset.txt"


def read_reset_date(path: Path = RESET_FILE) -> str | None:
    """The manual baseline reset date, or None. A missing or malformed file means no reset."""
    try:
        text = path.read_text(encoding="utf-8").strip()
        date_cls.fromisoformat(text)
        return text
    except (OSError, ValueError):
        return None


def classify(readable_by_date: dict[str, int], reset_date: str | None = None) -> dict[str, dict]:
    """For every date: {readable, expected (float|None), thin (bool|None)}. Dates are processed in order, so each
    date's baseline only uses earlier dates whose own status is already known."""
    out: dict[str, dict] = {}
    for d in sorted(readable_by_date):
        wd = date_cls.fromisoformat(d).weekday()
        baseline = [
            out[p]["readable"]
            for p in sorted(out, reverse=True)
            if date_cls.fromisoformat(p).weekday() == wd
            and out[p]["thin"] is not True
            and (reset_date is None or p >= reset_date)
        ][:BASELINE_SAME_WEEKDAYS]
        readable = readable_by_date[d]
        if len(baseline) < MIN_BASELINE:
            out[d] = {"readable": readable, "expected": None, "thin": None}
            continue
        expected = float(statistics.median(baseline))
        out[d] = {"readable": readable, "expected": expected, "thin": readable / expected < THIN_RATIO}
    return out


def readable_by_date(conn) -> dict[str, int]:
    """Read-only: newspapers per report date, from the stored reports.sources_included."""
    rows = conn.execute("SELECT report_date, sources_included FROM reports").fetchall()
    result = {}
    for report_date, sources in rows:
        try:
            result[report_date] = len(json.loads(sources or "[]"))
        except ValueError:
            result[report_date] = 0
    return result


def thin_day_status(conn, report_date: str, reset_date: str | None = None, mode: str | None = None) -> dict | None:
    """The banner data for one report date, or None when no banner applies (mode off, not thin, or no baseline)."""
    if (mode or THIN_DAY_MODE) != "warn":
        return None
    status = classify(readable_by_date(conn), reset_date if reset_date is not None else read_reset_date()).get(report_date)
    if not status or not status["thin"]:
        return None
    return status


def round_expected(expected: float) -> int:
    """Half up (8.5 -> 9), not Python's banker's rounding (round(8.5) == 8)."""
    return int(expected + 0.5)


def _short_date(report_date: str, lang: str) -> str:
    d = date_cls.fromisoformat(report_date)
    if lang == "en":
        return f"{d.day} {d.strftime('%B')} {d.year}"
    return f"{d.day}.{d.month}.{d.year}"


def banner_text(report_date: str, readable: int, expected: float, lang: str) -> str:
    """Numbers only: no newspaper names, no reasons, no adjectives (PLAN.md v2)."""
    d = _short_date(report_date, lang)
    y = round_expected(expected)
    if lang == "he":
        x = "עיתון אחד" if readable == 1 else f"{readable} עיתונים"
        return f"הדוח ל-{d} מבוסס על {x} בלבד, לעומת כ-{y} בדרך כלל."
    if lang == "de":
        x = "1 Zeitung" if readable == 1 else f"{readable} Zeitungen"
        return f"Der Bericht für den {d} basiert nur auf {x}, gegenüber üblicherweise etwa {y}."
    x = "1 newspaper" if readable == 1 else f"{readable} newspapers"
    return f"The report for {d} is based on only {x}, compared with about {y} usually."
