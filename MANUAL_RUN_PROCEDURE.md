# Manual backdated run (one-off report for a past day)

Used on 2026-12-06 for report date 2026-12-05 (commit `8a58e9e`), and the template for every restoration of an earlier day.
Applies when image-only editions of day D arrived late (after the daily run for D) and D's report is missing or thin.
Not a replacement for the daily pipeline: the daily path stays untouched. Needs the lead's approval for the day.

## Preconditions (check all, otherwise do not run)
1. At least 3 distinct MVP papers have files whose filename edition date is D (D-1 files may be included only for a restoration approved for that).
   Editions dated D+1 stay for D+1's own run.
2. Estimated balance above $25 (baseline minus `api_usage` since the baseline); run cost cap $4 (restoration days: $8 total per directive).
3. Not between 01:00 and 03:00, not the night before a biweekly run, and the whole run must finish before the next scheduled run
   (publish/push by 14:30). If rendering has not started 90 minutes before that, stop and revert `report_date`.
4. `automation_state/killswitch.flag` absent, failure counters 0.
5. `ocr_stage` on (`automation_state/config.json`, git-ignored; keep a copy of the previous file). Cap `ocr_max_pages` 450.

## Backups (before ANY live-DB write)
`cp data/processed/tracker.db <run_dir>/backup_<step>.db` and record `sha256sum`. Take one before fetch, one after fetch,
and one immediately before the `report_date` UPDATE. Backups live outside the repo.

## Steps, in order
1. **Metadata check (read-only, no download).** One Telegram metadata scan from a copy of the session file, deleted afterwards
   (`diag_*/run_*.sh` pattern; it refuses to run twice a day). List files since the last scan, keep MVP papers, read the edition date from the filename.
2. **Fetch through the regular pipeline:** `python -m src.ingestion.fetch` (run in the background with output to a file; image-only editions
   take 5-10 min each). New rows get `report_date` = today (the download day).
3. **Health check:** `python -m scripts.pdf_health_check --date <today> --ocr-aware` -> expect `needs_ocr`, 0 suspects.
4. **Extract:** `python -m src.extraction.extract`.
5. **OCR:** `python -m src.extraction.ocr --date <today> --ids <id,id,...>` (GeoOcrHelper must be running). Check per file: pages, average chars/page,
   pages under 200 chars (flag a file above 30%), seconds.
   Optional audit first: OCR 10 spread pages of a text-layer file and compare word multisets (`ocr_audit_*/audit.py`), stop below 90%.
6. **Screen and analyze per file, never blanket:** `python -m src.analysis.screen --file "<name part>"` for each file, then
   `python -m src.analysis.analyze --file-id <id>` for each file. While the rows still say today, `claim_report_date_on_first_scan` leaves them alone.
7. **Move the date, only now (after screen and analyze, before synthesize).** Backup + sha256, then one transaction:
   `UPDATE downloaded_files SET report_date='<D>' WHERE id IN (...)`. Doing it earlier would not survive screen (the claim rule moves it
   back to the processing day); doing it later would put the articles into today's report.
8. **Synthesize** `python -m src.reporting.synthesize --date <D>`, then **render** `python -m src.reporting.render --date <D>`
   and **publish** `python -m src.publishing.publish`. Expect the thin-day banner and `sources_included` listing only the papers that contributed.
9. **Checks:** orphan_review shows 0 new orphans from these files; key excerpts found in OCR page text (6-word window; two-column pages interleave,
   so check misses by hand against the page); Playwright over he/en/de x light/dark (0 console errors, no horizontal overflow, banner present);
   full test suite; cost from `python -m scripts.usage_report --since <date>` (split by newspaper for the report).
10. **Commit and push** (separate commit, message names the revert). Check `git status` first: `docs/` and `reports/` only.

## Next daily run
Files already in `downloaded_files` are skipped by fetch; every page is screened, so a blanket screen finds nothing. The day's report
must not duplicate D: verify after the run (distinct article ids, `sources_included`).

## Revert
`git revert <commit>`; delete D's `reports`/`report_sections`/links rows from `tracker.db` (or restore the pre-UPDATE backup);
set the files' `report_date` back to the download day; run `publish`.

## Restoration of an older day (files already ingested, report_date moved by a blanket screen)
Same steps from 6 on, plus two live-DB writes per day inside one transaction after backup + sha256:
delete the `page_screening` rows of that day's files only, and set `report_date = report_date_original` (the target day). No other day's files are touched.
