"""CLI:  python -m cb_corpus <command>

  list-banks                       show the 63 target banks
  discover [--banks us,ecb] [--types A3,F1] [--since 2015-01-01] [--download]
  bis-sitemap [--years 2024-2025] [--banks gb,jp] [--download] [--max-per-year N]
  bis-bridge [--years 1997-2026] [--banks gb,jp] [--write]
  report   [--years 2015-2025] [--banks ...] [--csv path]
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

from .banks import BIS_63
from .completeness import build_matrix, export_csv, summarize
from .config import Config
from .models import ContractRowError, LegacyKeyError
from .convert import convert_existing
from .pipeline import (run, run_bis_bridge, run_bis_sitemap, run_repec,
                       reindex_bis_from_disk, reindex_native_from_disk,
                       BISSitemapIndexEmpty)
from .retry_html import retry_failed
from .runreport import RunReport
from .taxonomy import FULL_SCOPE, by_code
from .vocabulary import write_vocabulary

# Work commands that build a RunReport, feed it through the pipeline, and
# ALWAYS write it (even on crash) before returning the doctrine exit code.
# Non-work commands (list-banks, dry tables, migrations, ...) are unaffected.
REPORTING_CMDS = {"discover", "bis-sitemap", "bis-bridge", "repec"}


def _runs_path() -> Path:
    """Where the run-report lands: CB_DATA_DIR override (tests), else
    Config's own data_dir. Config itself doesn't honor an env var for
    data_dir today, so CB_DATA_DIR is this CLI's own override, not a
    pre-existing Config mechanism."""
    base = os.environ.get("CB_DATA_DIR")
    data_dir = Path(base) if base else Config().data_dir
    return data_dir / "runs.jsonl"


def _date(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


def _years(s: str) -> list[int]:
    if "-" in s:
        a, b = s.split("-")
        return list(range(int(a), int(b) + 1))
    return [int(s)]


def _types(s: str) -> tuple:
    if not s:
        return FULL_SCOPE
    return tuple(by_code(c.strip()) for c in s.split(",") if c.strip())


def _non_negative(s: str) -> int:
    n = int(s)
    if n < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0, got {n}")
    return n


def _banks(s: str) -> list[str] | None:
    return [c for c in s.split(",") if c] or None


def _temps_moved_note(summary) -> str:
    """The sweep-orphans line's stale-temp moves, apart from the duplicate
    moves: " (N moved[, M move(s) failed])" after a --move run with stale
    temps, else ""."""
    if summary.dry_run or not summary.temps_stale:
        return ""
    failed = (f", {summary.temps_move_failed} move(s) failed"
              if summary.temps_move_failed else "")
    return f" ({summary.temps_moved} moved{failed})"


def _degraded(counts, *failure_keys: str) -> int:
    """Exit code of a maintenance command (TASK-86): 3 (degraded, as in the
    run-report doctrine) when any of `failure_keys` counts an operation that
    failed (a render, a move, a hash, a save, a crashed bank, a failed
    sitemap), else 0. Known leftovers of the data are findings, not
    failures: orphans found, rows unmatched, a URL the render guard refuses,
    a speech page without its text, an unresolved plan row."""
    return 3 if any((counts or {}).get(k, 0) for k in failure_keys) else 0


def _positive_int(raw: str) -> int:
    try:
        n = int(raw)
    except ValueError:
        n = 0
    if n < 1:
        raise argparse.ArgumentTypeError(f"expected an int >= 1, got {raw!r}")
    return n


def _days_or_off(raw: str):
    """A day (or month) limit for the wp-migrate guards: an int >= 0, or
    "off" (None)."""
    if str(raw).strip().lower() == "off":
        return None
    try:
        n = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an int >= 0 or 'off', got {raw!r}")
    if n < 0:
        raise argparse.ArgumentTypeError(f"expected an int >= 0 or 'off', got {raw!r}")
    return n


def _doctypes(text: str) -> tuple:
    return tuple(t.strip() for t in (text or "").split(",") if t.strip())


def main(argv: list[str] | None = None) -> int:
    """The CLI. A stored row or entry in a form this code no longer reads
    (models.ContractRowError: a manifest row outside the documents contract;
    models.LegacyKeyError: a recover-downloads input under a renamed key) is
    one `error: ...` line on stderr naming the fix, exit 1 -- not a
    traceback. A reporting command catches it first, like any crash, and
    records it in runs.jsonl as `outcome: failed` (exit 1 too)."""
    try:
        return _main(argv)
    except (ContractRowError, LegacyKeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _main(argv: list[str] | None) -> int:
    p = argparse.ArgumentParser(prog="cb_corpus")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list-banks")

    d = sub.add_parser("discover", help="Run per-bank adapter discovery.")
    d.add_argument("--banks", default="")
    d.add_argument("--types", default="", help="e.g. A3,F1 (default: full A-F)")
    d.add_argument("--since", type=_date, default=None)
    d.add_argument("--download", action="store_true",
                   help="actually fetch PDFs (default is dry-run: index only)")
    d.add_argument("--rounds", type=int, default=3,
                   help="re-crawl up to N times until no new docs and no errors "
                        "(idempotent; fills transient-failure gaps). Use a higher "
                        "value for a full rebuild. Ignored for dry-run.")
    d.add_argument("--native-only", action="store_true",
                   help="skip shared catalogs (BIS index, RePEc) — bank-site "
                        "sources only; the sync job's catalog phase owns those")

    b = sub.add_parser("bis-sitemap",
                       help="Single-pass discovery of all C1 speeches via BIS sitemaps.")
    b.add_argument("--years", default="", help="YYYY or YYYY-YYYY")
    b.add_argument("--banks", default="", help="restrict to bank codes")
    b.add_argument("--download", action="store_true")
    b.add_argument("--max-per-year", type=int, default=None,
                   help="cap entries per year (smoke-test only)")

    bb = sub.add_parser("bis-bridge",
                        help="One-shot: stamp each legacy /review/ C1 speech row with "
                             "its new BIS Drupal page and PDF (alt URLs, doc_id "
                             "unchanged). Resumable; dry-run unless --write.")
    bb.add_argument("--years", default="", help="YYYY or YYYY-YYYY (row date)")
    bb.add_argument("--banks", default="", help="restrict to bank codes")
    bb.add_argument("--write", action="store_true",
                    help="stamp the rows (default: dry-run, counts and CSV only)")

    rp = sub.add_parser("repec",
                        help="Discover/download RePEc working papers (D1/D2) with "
                             "IDEAS pagination, for all SERIES-wired banks.")
    rp.add_argument("--banks", default="", help="restrict to bank codes")
    rp.add_argument("--download", action="store_true",
                    help="actually fetch PDFs (default is dry-run: index only)")
    rp.add_argument("--incremental", action="store_true",
                    help="skip papers already known by their IDEAS page and stop "
                         "each series at the first fully-known listing page "
                         "(nightly mode; the weekly full sweep omits this)")

    rx = sub.add_parser("reindex-from-disk",
                        help="Rebuild manifest rows for on-disk docs missing from "
                             "the manifest, by replaying discovery (recovers exact "
                             "dates/titles; downloads no PDFs).")
    rx.add_argument("--source", choices=["native", "bis-sitemap"], default="native",
                    help="discovery to replay: native per-bank adapters (default, "
                         "covers C1/A/B/E/F from bank sites) or BIS sitemaps (C1)")
    rx.add_argument("--banks", default="", help="restrict to bank codes")
    rx.add_argument("--types", default="", help="native only: e.g. C1,A3 (default full A-F)")
    rx.add_argument("--years", default="", help="YYYY or YYYY-YYYY (restrict)")
    rx.add_argument("--write", action="store_true",
                    help="actually append manifest rows (default: dry-run report)")
    rx.add_argument("--titles", action="store_true",
                    help="bis-sitemap only: fetch each matched speech's detail page "
                         "for a human title (one HTTP request per matched file; slower)")

    so = sub.add_parser("sweep-orphans",
                        help="Quarantine on-disk files that have no manifest row and "
                             "duplicate an indexed document (moved to raw_orphans/, "
                             "mirror tree); report the rest. Dry-run unless --move.")
    so.add_argument("--banks", default="", help="restrict to bank codes")
    so.add_argument("--move", action="store_true",
                    help="actually move duplicates (default: dry-run, report only)")
    so.add_argument("--progress-every", type=int, default=1000,
                    help="stderr progress line every N files examined (default 1000)")
    so.add_argument("--temp-min-age-hours", type=float, default=24.0,
                    help="leave alone .part temps younger than this (a running job may "
                         "still write them); older ones are reported as stale temps "
                         "and moved with --move (default 24)")

    ap = sub.add_parser("audit-pdfs",
                        help="Read-only: check every .pdf artifact of the manifests against the "
                             "content rules (magic, size floor, %%%%EOF window); CSV of the "
                             "failing rows and a JSON summary. Writes nothing else (reading the manifests "
                             "may repair a torn final line, like every command).")
    ap.add_argument("--banks", default="", help="restrict to bank codes")
    ap.add_argument("--csv", default="", help="CSV of failing rows (default reports/pdf_audit.csv)")
    ap.add_argument("--tail-bytes", type=int, default=None,
                    help="trailing bytes searched for the last %%%%EOF of a failing file "
                         "(default 1 MiB, at least 2048)")

    ra = sub.add_parser("replace-artifact",
                        help="Run a reviewed plan CSV (doc_id,action,candidates,note): "
                             "replace a stored artifact with the first candidate URL (or "
                             "Wayback capture) that passes the content check, or retire a "
                             "duplicate ghost row onto its owner. Dry-run unless --write; "
                             "JSON summary on stdout, CSV in reports/replace_artifact.csv.")
    ra.add_argument("--plan", required=True, help="plan CSV path")
    ra.add_argument("--write", action="store_true",
                    help="write the files and manifest rows (default: dry-run; candidates "
                         "are still fetched to say what would win)")
    ra.add_argument("--csv", default="",
                    help="report CSV path (default reports/replace_artifact.csv)")
    ra.add_argument("--wayback-max-captures", type=int, default=None,
                    help="captures tried for the `wayback` keyword, newest distinct "
                         "payloads first (default 10)")
    ra.add_argument("--evidence", default="",
                    help="TASK-175: the abstract-pdfs evidence JSONL (required when the "
                         "plan has `paper` rows)")
    ra.add_argument("--cache-dir", default="",
                    help="TASK-175: the abstract-pdfs byte cache (PDFs by sha256)")
    ra.add_argument("--allow-newer", action="append", default=[], metavar="REASON",
                    choices=("re-upload", "live-file", "later-capture", "captured-late",
                             "evidence-missing"),
                    help="write the `paper` lines that may be newer than their row's date for "
                         "this reason (repeatable): re-upload, live-file, later-capture, "
                         "captured-late, evidence-missing. Without it they are left undone "
                         "(needs-approval:<reason>); a line with several reasons needs "
                         "each of them allowed")
    ra.add_argument("--min-delay", type=float, default=2.0,
                    help="TASK-175 actions: seconds between two requests to one host "
                         "(default 2.0)")
    ra.add_argument("--stop-after-refusals", type=int, default=5,
                    help="TASK-175 actions: refusals in a row that stop a host (default 5)")
    ra.add_argument("--wayback-timeout", type=float, default=300.0,
                    help="TASK-175 actions: seconds allowed for one web.archive.org answer "
                         "(default 300)")

    ap = sub.add_parser("abstract-pdfs",
                        help="TASK-175, read-only: for one bank's abstract-page rows "
                             "(text/html), find the paper's PDF (oldest Wayback capture "
                             "that passes the number + title check), or a page to "
                             "render, or a duplicate row; write a replace-artifact plan, "
                             "an evidence JSONL and a byte cache under "
                             "reports/abstract_pdfs/. Exit 3 when a row was left "
                             "wayback-unavailable or a host was stopped.")
    ap.add_argument("--bank", required=True, help="bank code (one bank per run)")
    ap.add_argument("--doc-ids", default="", help="file with one doc_id per line (subset)")
    ap.add_argument("--out-dir", default="",
                    help="output folder (default reports/abstract_pdfs)")
    ap.add_argument("--no-cache", action="store_true", help="do not keep the chosen PDFs")
    ap.add_argument("--min-delay", type=float, default=2.0,
                    help="seconds between two requests to one host (default 2.0)")
    ap.add_argument("--stop-after-refusals", type=int, default=5,
                    help="403/429/challenges in a row that stop a host (default 5)")
    ap.add_argument("--title-pages", type=int, default=2,
                    help="pages of the PDF searched for the title (default 2)")
    ap.add_argument("--title-min-tokens", type=int, default=4,
                    help="titles with fewer distinct words must match as a phrase (default 4)")
    ap.add_argument("--title-min-overlap", type=float, default=0.8,
                    help="share of the title's words found together (default 0.8)")
    ap.add_argument("--revision-window-days", type=int, default=365,
                    help="capture later than the paper's date by more than this "
                         "-> revision_possible (default 365)")
    ap.add_argument("--live-fallback", choices=("index-answered", "never"),
                    default="index-answered",
                    help="use the live PDF when the Wayback index answered but no "
                         "capture passed (default), or never")
    ap.add_argument("--wayback-max-captures", type=int, default=10,
                    help="oldest distinct captures tried per URL form (default 10)")
    ap.add_argument("--mimes", default="text/html",
                    help="comma list of row mime types in scope (default text/html)")
    ap.add_argument("--wayback-timeout", type=float, default=300.0,
                    help="seconds allowed for one web.archive.org answer (read and total; "
                         "a CDX prefix query can take ~100 s; default 300)")
    ap.add_argument("--ca-old-forms", choices=("required", "skip"), default="required",
                    help="Bank of Canada: read the Wayback index of the old "
                         "bankofcanada.ca files (default required)")

    ud = sub.add_parser("url-duplicates",
                        help="Read-only: list rows whose document_url is one URL after "
                             "normalisation (duplicate slashes), keep one per group, and "
                             "write a replace-artifact plan retiring the others. JSON "
                             "summary on stdout; report in reports/url_duplicates.csv.")
    ud.add_argument("--plan", default="",
                    help="plan CSV path (default reports/url_duplicates_plan.csv)")
    ud.add_argument("--csv", default="",
                    help="report CSV path (default reports/url_duplicates.csv)")

    r = sub.add_parser("report")
    r.add_argument("--banks", default="")
    r.add_argument("--years", type=_years, default=_years("2015-2025"))
    r.add_argument("--csv", default="")

    c = sub.add_parser("convert-html",
                       help="Render every text/html artifact to PDF (Chrome).")
    c.add_argument("--dry-run", action="store_true",
                   help="Show what would be converted without running Chrome.")
    c.add_argument("--skip-doctypes", default="D1",
                   help="comma list of doc types left alone (default D1: abstract pages, "
                        "TASK-175); \"\" converts every type")

    bst = sub.add_parser("bis-speech-text",
                         help="Re-print stored HTML-only BIS speeches from their speech "
                              "text, offline (TASK-74.1). Dry run unless --write; exit 3 "
                              "when a row has no text, no stored page or failed to print.")
    bst.add_argument("--write", action="store_true",
                     help="Replace the PDFs and append reports/bis_speech_text.jsonl.")

    rh = sub.add_parser("retry-html",
                   help="Retry every still-failed text/html with escalating "
                        "strategies; write data/failed_urls.txt at the end.")
    rh.add_argument("--skip-doctypes", default="D1",
                    help="comma list of doc types left alone (default D1: abstract pages, "
                         "TASK-175); \"\" retries every type")

    wm = sub.add_parser("wp-migrate",
                        help="WP v3: replace RePEc YYYY-MM-01 dates on existing "
                             "D1/D2 rows with native bank-site day dates. Default "
                             "dry-run (report + CSV, no writes); --write applies "
                             "the metadata fixes in place. Never downloads PDFs.")
    wm.add_argument("--banks", default="", help="restrict to wired banks (e.g. ecb)")
    wm.add_argument("--csv", default="", help="CSV output path (default data/reports/wp_migrate.csv)")
    wm.add_argument("--write", action="store_true",
                    help="apply the date fixes to the manifest (metadata only: "
                         "date/precision/source/handle/alt_urls; doc_id unchanged)")
    # Date guards (TASK-82, see wp_migrate.MigrateGuards): a guarded row keeps
    # its date and the CSV's date_guard column says why. "off" disables a limit.
    wm.add_argument("--exclude", default="",
                    help="file of doc_ids to leave alone (one per line, # comments)")
    from .wp_migrate import MigrateGuards as _G
    _g = _G()
    wm.add_argument("--max-earlier-days", type=_days_or_off, default=_g.max_earlier_days,
                    help=f"flag, not apply, a move earlier than N days "
                         f"(default {_g.max_earlier_days}; off)")
    wm.add_argument("--max-later-days", type=_days_or_off, default=_g.max_later_days,
                    help=f"keep the date when the move is later than N days: a site "
                         f"re-upload (default {_g.max_later_days}; off)")
    wm.add_argument("--seq-max-days", type=_days_or_off, default=_g.seq_max_days,
                    help=f"keep the date when it is N days later than the median of "
                         f"the next paper numbers (default {_g.seq_max_days}; off)")
    wm.add_argument("--seq-window", type=_positive_int, default=_g.seq_window,
                    help=f"how many next paper numbers the sequence check reads "
                         f"(default {_g.seq_window})")
    wm.add_argument("--max-upload-gap-months", type=_days_or_off,
                    default=_g.max_upload_gap_months,
                    help=f"keep the date when the stored file's upload month is more "
                         f"than N months from it (default {_g.max_upload_gap_months}; off)")

    cm = sub.add_parser("c2-migrate",
                        help="One-shot enrichment of ecb C2 rows from the foedb DB "
                             "(titles/dates/alt_urls). Dry-run by default.")
    cm.add_argument("--write", action="store_true",
                    help="apply the enrichment to the manifest (metadata only: "
                         "title/date/precision/source/alt_urls; doc_id/document_url unchanged)")

    wd = sub.add_parser("wp-dates",
                        help="WP v3 phase 4: recover the publication DAY for legacy "
                             "month/year-precision D1/D2 rows via PDF /CreationDate + "
                             "Wayback (month-constrained), into the committed "
                             "data/wp_dates_index.jsonl. Default dry-run; --write applies.")
    wd.add_argument("--banks", default="", help="restrict to banks (default: ecb,us,jp,gb,de)")
    wd.add_argument("--csv", default="", help="CSV output path (default data/reports/wp_dates.csv)")
    wd.add_argument("--write", action="store_true",
                    help="apply recovered days to the manifest + append to the index")
    wd.add_argument("--no-wayback", action="store_true",
                    help="PDF /CreationDate only — skip the (slow) Wayback rung")
    wd.add_argument("--apply-only", action="store_true",
                    help="replay the committed index onto the manifest (no recovery, "
                         "no network) — what a fresh clone runs to materialise dates")

    pd = sub.add_parser("policy-dates",
                        help="Backfill the policy core (default A1,A2,A3,B1,E1,F1 of "
                             "ecb,us,gb,au,ca,jp): the best date each row's own title or "
                             "URL carries, an honest date_precision and a date_kind. "
                             "No network. Default dry-run (CSV to read); --write applies "
                             "(date keys only; doc_id/sha256/local_path untouched).")
    pd.add_argument("--banks", default="",
                    help="restrict to bank codes (default: ecb,us,gb,au,ca,jp)")
    pd.add_argument("--types", default="",
                    help="restrict to doc types (default: A1,A2,A3,B1,E1,F1)")
    pd.add_argument("--csv", default="",
                    help="CSV output path (default data/reports/policy_dates.csv)")
    pd.add_argument("--write", action="store_true",
                    help="apply the plan to the manifest (idempotent)")
    pd.add_argument("--allow-moves", action="store_true",
                    help="also apply evidence that moves a date OUT of the period its "
                         "stored value asserts (default: such rows are reported as "
                         "`mismatch` and left alone). Needs --banks and/or --types. "
                         "Files are never moved: a date moved to another year leaves "
                         "local_path under the old year folder")

    rc = sub.add_parser("repec-check",
                        help="WP v3 phase 2: audit RePEc/IDEAS coverage vs the manifest "
                             "(missing papers per bank). Never downloads.")
    rc.add_argument("--banks", default="", help="restrict to wired banks (default: all)")
    rc.add_argument("--csv", default="", help="CSV output path (default data/reports/repec_check.csv)")
    rc.add_argument("--reverse-csv", default="",
                    help="CSV of manifest rows RePEc does not list "
                         "(default data/reports/repec_check_reverse.csv)")
    rc.add_argument("--grace-days", type=int, default=45,
                    help="grace window (decision Q4, default 45): a manifest row RePEc does "
                         "not list yet is `pending_repec` within this many days of its date; "
                         "also splits missing papers into missing_recent / missing_legacy")

    rr = sub.add_parser("repec-reconcile",
                        help="Stamp IDEAS source_urls onto uniquely-matched manifest "
                             "rows (dry-run by default; --write applies). "
                             "--propose / --apply-csv: human-approved reconciliation "
                             "for RePEc/published title drift (spec §B2).")
    rr.add_argument("--banks", default="")
    rr.add_argument("--write", action="store_true",
                    help="plain mode: apply the strict-cascade stamps; "
                         "with --apply-csv: apply the human-approved stamps "
                         "(without it, --apply-csv is a dry-run report); "
                         "invalid together with --propose (propose never writes)")
    rr.add_argument("--csv", default="",
                    help="output report CSV path (default data/reports/repec_reconcile.csv, "
                         "or repec_reconcile_propose.csv / repec_reconcile_apply.csv "
                         "for --propose / --apply-csv respectively)")
    rr.add_argument("--propose", action="store_true",
                    help="write a ranked-candidate CSV for every unmatched listing "
                         "entry (up to 3 candidates each, approve column left empty "
                         "for a human to fill in) -- never writes manifests")
    rr.add_argument("--apply-csv", default="",
                    help="path to a --propose CSV a human has edited (approve in "
                         "x|yes|1|oui); stamps exactly the approved pairs, "
                         "re-validated against the live manifest. Guards (the CSV "
                         "is untrusted human input): rows are skipped with "
                         "bad-ideas-url (ideas_url doesn't look like an IDEAS paper "
                         "page) or bad-doc-type (target row isn't D1/D2); --banks "
                         "is invalid together with --apply-csv (the bank comes from "
                         "each CSV row); --csv must not be the same path as "
                         "--apply-csv (would overwrite the decision record you are "
                         "reading)")

    rdl = sub.add_parser("recover-downloads",
                        help="Inventory-driven Wayback recovery for documents that "
                             "failed every prior download attempt "
                             "(data/download_errors.jsonl). Default dry-run (CSV "
                             "classification only); --download saves recoverable ones.")
    rdl.add_argument("--banks", default="")
    rdl.add_argument("--download", action="store_true",
                     help="actually save recoverable documents (default: dry-run report)")
    rdl.add_argument("--csv", default="", help="CSV output path (default data/reports/recover_downloads.csv)")
    rdl.add_argument("--candidates", default="",
                     help="JSONL of externally-recovered docs ({dead_document_url, file_path, "
                          "recovered_from: wayback|bank_site|mirror, final_url, title?}; "
                          "a line still using the old key dead_pdf_url is refused) -- "
                          "switches to candidates-only mode, no CDX walk; --download registers "
                          "them into the corpus via Storage.reindex")
    rdl.add_argument("--seed-quarantine", default="",
                     help="JSONL of {url, reason?} lines to seed as already-quarantined "
                          "(for docs confirmed unrecoverable after a manual hunt) -- may be "
                          "combined with --candidates or used alone")

    cw = sub.add_parser("cadence-watch",
                        help="Median-gap publication-cadence watchdog: report "
                             "overdue/soon/on-track per (bank, doc_type) series. "
                             "Default dry-run (prints the table only); --write "
                             "emits data/cadence.jsonl and updates "
                             "data/cadence_state.jsonl (new-silence alerting).")
    cw.add_argument("--write", action="store_true",
                    help="write data/cadence.jsonl + update cadence_state.jsonl "
                         "(default: dry-run table only, no files touched)")

    lsh = sub.add_parser("local-sha256",
                         help="Fill local_sha256, the hash of the stored file, on the rows whose "
                              "file is a PDF made from the fetched page. Hashes the files on "
                              "disk, no network. Dry-run unless --write (idempotent); a stored "
                              "hash that differs from its file is reported, never overwritten. "
                              "JSON summary on stdout, CSV in reports/local_sha256.csv; exit 3 "
                              "when a row was left without a sure hash.")
    lsh.add_argument("--write", action="store_true", help="apply to the manifests")
    lsh.add_argument("--banks", default="", help="restrict to bank codes")
    lsh.add_argument("--csv", default="",
                     help="report CSV path (default reports/local_sha256.csv)")

    from .sources.bdf_wp import MIN_PLACEHOLDER_RUN as _min_run
    fmd = sub.add_parser("fr-month-dates",
                         help="Relabel stored Banque de France working papers whose day is a "
                              "placeholder of the legacy year pages (the 1st or the last day "
                              "of a month): date on the 1st, date_precision month, nothing "
                              "else. No network. Dry-run unless --write (idempotent); JSON "
                              "summary on stdout, CSV in reports/fr_month_dates.csv; exit 3 "
                              "when a row changed during the run.")
    fmd.add_argument("--write", action="store_true", help="apply to the manifest")
    fmd.add_argument("--csv", default="",
                     help="report CSV path (default reports/fr_month_dates.csv); a report "
                          "that lists relabelled rows is never overwritten: the next run "
                          "writes <name>-2.csv")
    fmd.add_argument("--min-run", type=int, default=_min_run,
                     help="in a year that also has real days, the shortest run of consecutive "
                          "papers on a 1st (or on a month end) read as placeholders "
                          f"(default {_min_run}, at least 2)")

    mdu = sub.add_parser("migrate-document-url",
                         help="One-shot for the 2026-11-19 field rename: rename the stored "
                              "key pdf_url -> document_url in every per-bank manifest "
                              "(and data/download_errors.jsonl), under each file's sidecar "
                              "lock, key position and values unchanged. Default dry-run "
                              "(counts only); exit 1 when a row carries both names.")
    mdu.add_argument("--banks", default="",
                     help="restrict to these manifests (download_errors.jsonl is then skipped)")
    mdu.add_argument("--write", action="store_true",
                     help="rewrite the files (idempotent: a second run renames nothing)")

    mc = sub.add_parser("migrate-contract",
                        help="One-shot for the documents contract (2026-11-20): rewrite "
                             "every per-bank manifest row in the contract form (corpus, "
                             "bank_code -> source_code, local_path/html_path without the "
                             "data/ prefix, undated rows without date_precision/date_kind) "
                             "under each file's sidecar lock, and write vocabulary.json at "
                             "the data root. Default dry-run (counts only); exit 1 when a "
                             "row carries both bank_code and source_code, an absolute "
                             "path outside the data root, or anything else the readers "
                             "would still refuse (refused=N, left as is).")
    mc.add_argument("--banks", default="",
                    help="restrict to these manifests")
    mc.add_argument("--write", action="store_true",
                    help="rewrite the files (idempotent: a second run upgrades nothing)")
    mc.add_argument("--show-ids", type=_non_negative, default=None, metavar="N",
                    help="how many doc_ids the report lists per kind of error and "
                         "file, and how many refused rows it explains one line "
                         "each (default 20; 0 = all)")

    args = p.parse_args(argv)
    banks = _banks(getattr(args, "banks", ""))

    if args.cmd == "list-banks":
        for b in BIS_63:
            flag = "  (verify domain)" if b.verify else ""
            print(f"{b.code:4} {b.name:48} {b.homepage}{flag}")
        print(f"\n{len(BIS_63)} banks")
        return 0

    if args.cmd in REPORTING_CMDS:
        report = RunReport("central-bank-corpus", args.cmd)
        try:
            # The corpus vocabulary (documents contract) at the data root,
            # beside runs.jsonl: rewritten only when the code changed it. A
            # failure must not cost the night its crawl: logged, run degraded.
            try:
                write_vocabulary(_runs_path().parent)
            except OSError as exc:
                msg = f"vocabulary.json not written: {exc}"
                print(f"[{args.cmd}] WARNING: {msg}", file=sys.stderr, flush=True)
                report.degrade(msg)
            if args.cmd == "discover":
                scope = _types(args.types)
                results = run(bank_codes=banks, scope=scope, since=args.since,
                              dry_run=not args.download, max_rounds=args.rounds,
                              native_only=args.native_only, report=report)
                for code, counts in results.items():
                    print(f"{code}: {counts}")

            elif args.cmd == "bis-sitemap":
                years = _years(args.years) if args.years else None
                since = date(min(years), 1, 1) if years else None
                until = date(max(years), 12, 31) if years else None
                only = set(banks) if banks else None
                counts = run_bis_sitemap(
                    since=since, until=until, only_banks=only,
                    dry_run=not args.download, max_per_year=args.max_per_year,
                    report=report,
                )
                print("bis-sitemap:", counts)

            elif args.cmd == "bis-bridge":
                years = _years(args.years) if args.years else None
                counts = run_bis_bridge(
                    write=args.write,
                    years=(min(years), max(years)) if years else None,
                    banks=set(banks) if banks else None,
                    report=report,
                )
                print("bis-bridge:", counts)

            elif args.cmd == "repec":
                results = run_repec(bank_codes=banks, dry_run=not args.download,
                                    incremental=args.incremental, report=report)
                for code, counts in results.items():
                    print(f"{code}: {counts}")
        except Exception as exc:
            rc = report.finish(fatal=f"{type(exc).__name__}: {exc}")
            report.write(str(_runs_path()))
            return rc
        rc = report.finish()
        report.write(str(_runs_path()))
        return rc

    if args.cmd == "reindex-from-disk":
        years = _years(args.years) if args.years else None
        mn = min(years) if years else None
        mx = max(years) if years else None
        if args.source == "bis-sitemap":
            try:
                counts = reindex_bis_from_disk(
                    only_banks=set(banks) if banks else None,
                    dry_run=not args.write, fetch_titles=args.titles,
                    min_year=mn, max_year=mx,
                )
            except BISSitemapIndexEmpty as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
        else:
            counts = reindex_native_from_disk(
                bank_codes=banks, scope=_types(args.types),
                dry_run=not args.write, min_year=mn, max_year=mx,
            )
        print(f"reindex-from-disk ({args.source}):", counts)
        return _degraded(counts, "bad-content", "failed_banks", "discovery_errors",
                         "failed_years")

    if args.cmd == "report":
        rows = build_matrix(args.years, bank_codes=banks)
        print("summary:", summarize(rows))
        if args.csv:
            export_csv(rows, args.csv)
            print("wrote", args.csv)
        return 0

    if args.cmd == "convert-html":
        counts = convert_existing(dry_run=args.dry_run,
                                  skip_doctypes=_doctypes(args.skip_doctypes))
        print("convert-html:", counts)
        return _degraded(counts, "error")

    if args.cmd == "bis-speech-text":
        from . import bis_speech_text_migrate as bst_mod
        counts = bst_mod.migrate_speech_text(bst_mod.Config(), write=args.write)
        print("bis-speech-text:", counts, "(dry run)" if not args.write else "")
        return bst_mod.exit_code(counts)

    if args.cmd == "retry-html":
        counts = retry_failed(skip_doctypes=_doctypes(args.skip_doctypes))
        print("retry-html:", counts)
        return _degraded(counts, "still-fail")

    if args.cmd == "wp-migrate":
        from . import wp_migrate
        try:
            excluded = (wp_migrate.read_exclude_file(args.exclude)
                        if args.exclude else frozenset())
        except (OSError, UnicodeDecodeError) as exc:
            print(f"error: --exclude: {exc}", file=sys.stderr)
            return 2
        guards = wp_migrate.MigrateGuards(
            max_earlier_days=args.max_earlier_days, max_later_days=args.max_later_days,
            seq_max_days=args.seq_max_days, seq_window=args.seq_window,
            max_upload_gap_months=args.max_upload_gap_months,
            exclude_doc_ids=excluded)
        try:
            wp_migrate.run_wp_migrate(bank_codes=banks, csv_path=args.csv or None,
                                      write=args.write, guards=guards)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.cmd == "c2-migrate":
        from .c2_migrate import run_c2_migrate
        from .http import Fetcher
        cfg = Config()
        run_c2_migrate(cfg, Fetcher(cfg), write=args.write)
        return 0

    if args.cmd == "wp-dates":
        from .wp_dates import run_wp_dates
        run_wp_dates(bank_codes=banks, csv_path=args.csv or None, write=args.write,
                     use_wayback=not args.no_wayback, apply_only=args.apply_only)
        return 0

    if args.cmd == "policy-dates":
        from .policy_dates import run_policy_dates
        types = [c.strip() for c in args.types.split(",") if c.strip()] or None
        if args.allow_moves and not (banks or types):
            pd.error("--allow-moves needs an explicit scope: --banks and/or --types")
        run_policy_dates(bank_codes=banks, doc_types=types, write=args.write,
                         csv_path=args.csv or None, refine_only=not args.allow_moves)
        return 0

    if args.cmd == "repec-check":
        from .repec_check import run_repec_check
        run_repec_check(bank_codes=banks, csv_path=args.csv or None,
                        reverse_csv_path=args.reverse_csv or None,
                        grace_days=args.grace_days)
        return 0

    if args.cmd == "repec-reconcile":
        if args.propose and args.apply_csv:
            rr.error("--propose and --apply-csv are mutually exclusive")
        if args.propose and args.write:
            rr.error("--propose never writes manifests (drop --write)")
        if args.apply_csv and banks:
            rr.error("--banks has no effect with --apply-csv (the bank comes "
                     "from each CSV row) -- drop --banks")
        if args.apply_csv and args.csv:
            same = os.path.realpath(args.csv) == os.path.realpath(args.apply_csv)
            if not same and os.path.exists(args.csv):
                # realpath resolves symlinks but not case-only aliases (e.g. a
                # case-insensitive APFS volume) -- samefile is stat-based
                # (dev/inode) and catches those too. Both targets must exist
                # for samefile; --apply-csv is always an existing file here.
                try:
                    same = os.path.samefile(args.csv, args.apply_csv)
                except OSError:
                    pass
            if same:
                rr.error("--csv must not be the same path as --apply-csv (would "
                         "overwrite the decision record you are reading)")
        if args.propose:
            from .repec_check import run_reconcile_propose
            run_reconcile_propose(bank_codes=banks, csv_path=args.csv or None)
        elif args.apply_csv:
            from .repec_check import run_reconcile_apply
            run_reconcile_apply(args.apply_csv, write=args.write, csv_path=args.csv or None)
        else:
            from .repec_check import run_repec_reconcile
            run_repec_reconcile(bank_codes=banks, write=args.write, csv_path=args.csv or None)
        return 0

    if args.cmd == "audit-pdfs":
        import json as _json
        from . import pdf_audit
        try:
            summary = pdf_audit.audit_pdfs(
                Config(), banks=banks or None, csv_path=args.csv or None,
                tail_bytes=(pdf_audit.DEFAULT_TAIL_BYTES if args.tail_bytes is None
                            else args.tail_bytes))
        except (OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(_json.dumps(asdict(summary)))
        print(f"audit-pdfs: {summary.rows_checked} PDF rows, {summary.ok} ok, "
              f"{summary.failing} failing {summary.by_reason} -> {summary.csv_path}")
        return 0

    if args.cmd == "replace-artifact":
        import json as _json
        from . import replace_artifact as _ra
        from .abstract_rules import load_rules
        from .http import Fetcher as _Fetcher
        from .polite import PoliteFetcher
        cfg = Config()
        polite = None
        try:
            if any(p.action in _ra.SWAP_ACTIONS for p in _ra.load_plan(args.plan)):
                polite = PoliteFetcher(_Fetcher(cfg), min_delay=args.min_delay,
                                       stop_after_refusals=args.stop_after_refusals,
                                       challenge_headers=load_rules().g("challenge_headers", []),
                                       host_timeouts={"web.archive.org": args.wayback_timeout})
        except _ra.PlanError:
            polite = None              # replace_artifacts reports the unusable plan
        except Exception as exc:  # noqa: BLE001 - a bad rules file or option
            print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        try:
            summary = _ra.replace_artifacts(
                cfg, args.plan, write=args.write, csv_path=args.csv or None,
                wayback_max_captures=(_ra.DEFAULT_WAYBACK_MAX_CAPTURES
                                      if args.wayback_max_captures is None
                                      else args.wayback_max_captures),
                evidence_path=args.evidence or None, cache_dir=args.cache_dir or None,
                polite=polite, allow_newer=args.allow_newer)
        except _ra.PlanError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(_json.dumps(asdict(summary)))
        print(f"replace-artifact{' (dry-run)' if summary.dry_run else ''}: "
              f"{len(summary.rows)} plan rows {summary.counts} -> {summary.csv_path}",
              file=sys.stderr)
        for bank, held in sorted(summary.needs_approval.items()):
            print(f"replace-artifact: {bank}: {held['lines']} line(s) left undone, the paper may "
                  f"be newer than the row's date: "
                  + ", ".join(f"{k} {n}" for k, n in sorted(held.items()) if k != "lines"),
                  file=sys.stderr)
        return _degraded(summary.counts, "error", "changed-since-plan", "row-changed-since-plan",
                         "orphan-move-failed", "fetch-failed")

    if args.cmd == "abstract-pdfs":
        import json as _json
        from .abstract_pdfs import PlanOpts, run_abstract_pdfs
        from .abstract_rules import load_rules
        from .http import Fetcher as _Fetcher
        from .polite import PoliteFetcher
        cfg = Config()
        try:
            out_dir = Path(args.out_dir) if args.out_dir else cfg.reports_dir / "abstract_pdfs"
            opts = PlanOpts(
                min_delay=args.min_delay, stop_after_refusals=args.stop_after_refusals,
                title_pages=args.title_pages, title_min_tokens=args.title_min_tokens,
                title_min_overlap=args.title_min_overlap,
                revision_window_days=args.revision_window_days,
                live_fallback=args.live_fallback,
                wayback_max_captures=args.wayback_max_captures,
                mimes=tuple(m.strip() for m in args.mimes.split(",") if m.strip()),
                cache_dir=None if args.no_cache else out_dir / "cache",
                ca_old_forms=args.ca_old_forms, out_dir=out_dir)
            doc_ids = None
            if args.doc_ids:
                doc_ids = {l.strip().lower() for l in Path(args.doc_ids).read_text().splitlines()
                           if l.strip()}
        except (ValueError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        rules = load_rules()
        if args.wayback_timeout <= 0:
            print("error: --wayback-timeout must be > 0", file=sys.stderr)
            return 1
        polite = PoliteFetcher(_Fetcher(cfg), min_delay=opts.min_delay,
                               stop_after_refusals=opts.stop_after_refusals,
                               challenge_headers=rules.g("challenge_headers", []),
                               host_timeouts={"web.archive.org": args.wayback_timeout})
        try:
            summary = run_abstract_pdfs(cfg, args.bank, fetcher=polite, rules=rules, opts=opts,
                                        doc_ids=doc_ids)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(_json.dumps(summary))
        print(f"abstract-pdfs {args.bank}: {summary['rows']} rows {summary['counts']} "
              f"unresolved {summary['unresolved']} -> {summary['plan']}", file=sys.stderr)
        return 3 if summary["degraded"] else 0

    if args.cmd == "url-duplicates":
        import json as _json
        from . import url_duplicates as _ud
        cfg = Config()
        groups = _ud.find_url_duplicates(cfg)
        report = Path(args.csv) if args.csv else cfg.reports_dir / "url_duplicates.csv"
        plan = Path(args.plan) if args.plan else cfg.reports_dir / "url_duplicates_plan.csv"
        _ud.write_report(groups, report)
        n = _ud.write_plan(groups, plan)
        undecided = sum(g.keep is None for g in groups)
        print(_json.dumps({"groups": len(groups), "rows_to_retire": n, "undecided": undecided,
                           "report": str(report), "plan": str(plan)}))
        print(f"url-duplicates: {len(groups)} group(s), {n} row(s) to retire, "
              f"{undecided} undecided -> {plan}", file=sys.stderr)
        if undecided:
            print(f"!! url-duplicates: {undecided} group(s) left out of the plan (no rule "
                  f"names the row to keep): see role=undecided in {report}", file=sys.stderr)
        return 0

    if args.cmd == "sweep-orphans":
        import json as _json
        from . import orphans
        try:
            summary = orphans.sweep_orphans(
                Config(), banks=set(banks) if banks else None, move=args.move,
                progress_every=args.progress_every,
                temp_min_age=args.temp_min_age_hours * 3600,
            )
        except (OSError, ValueError) as exc:   # FileNotFoundError is an OSError
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(_json.dumps(asdict(summary)))
        gib = summary.bytes_duplicates / (1024 ** 3)
        scope = f" [banks: {','.join(summary.banks)}]" if summary.banks else ""
        print(f"sweep-orphans{scope}: {summary.orphans} orphans / {summary.duplicates} duplicates "
              f"({gib:.2f} GiB) / {summary.unindexed} unindexed — moved {summary.moved}"
              f"{' (dry-run)' if summary.dry_run else ''}"
              f"{f', {summary.move_failed} move(s) failed' if summary.move_failed else ''}"
              f"{f', {summary.owner_missing} kept (owner file missing)' if summary.owner_missing else ''}"
              f"{f', {summary.hash_failed} hash failure(s)' if summary.hash_failed else ''}"
              f"{f', {summary.temps_stale} stale temp(s)' if summary.temps_stale else ''}"
              f"{_temps_moved_note(summary)}")
        return _degraded(asdict(summary), "move_failed", "hash_failed", "temps_move_failed")

    if args.cmd == "cadence-watch":
        from .cadence import run_cadence_watch
        run_cadence_watch(Config(), write=args.write)
        return 0

    if args.cmd == "fr-month-dates":
        import json as _json
        from .fr_month_dates import run_fr_month_dates
        try:
            summary = run_fr_month_dates(Config(), write=args.write, csv_path=args.csv or None,
                                         min_run=args.min_run)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(_json.dumps(summary))
        print(f"fr-month-dates{' (dry-run)' if summary['dry_run'] else ''}: "
              f"{summary['counts']} {summary['by_year']} -> {summary['csv_path']}",
              file=sys.stderr)
        return _degraded(summary["counts"], "row-changed")

    if args.cmd == "local-sha256":
        import json as _json
        from .local_sha256 import FAILURES, run_local_sha256
        summary = run_local_sha256(Config(), write=args.write, bank_codes=banks,
                                   csv_path=args.csv or None)
        print(_json.dumps(summary))
        print(f"local-sha256{' (dry-run)' if summary['dry_run'] else ''}: "
              f"{summary['counts']} -> {summary['csv_path']}", file=sys.stderr)
        return _degraded(summary["counts"], *FAILURES)

    if args.cmd == "migrate-document-url":
        from . import document_url_migrate as _mdu
        try:
            results = _mdu.migrate_document_url(Config(), write=args.write,
                                                bank_codes=banks)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        for line in _mdu.report_lines(results, write=args.write):
            print(line)
        return 1 if _mdu.summary(results)["both"] else 0

    if args.cmd == "migrate-contract":
        from . import contract_migrate as _mc
        try:
            result = _mc.migrate_contract(Config(), write=args.write, bank_codes=banks)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        show = _mc.SHOW_IDS_DEFAULT if args.show_ids is None else args.show_ids
        for line in _mc.report_lines(result, write=args.write, show_ids=show):
            print(line)
        t = _mc.summary(result)
        return 1 if (t["both"] or t["bad_path"] or t["refused"]) else 0

    if args.cmd == "recover-downloads":
        from .recover import run_recover_downloads
        results = run_recover_downloads(bank_codes=banks, download=args.download,
                                        csv_path=args.csv or None,
                                        candidates=args.candidates or None,
                                        seed_quarantine=args.seed_quarantine or None)
        for code, counts in results.items():
            print(f"{code}: {counts}")
        return max((_degraded(c, "error") for c in results.values()), default=0)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
