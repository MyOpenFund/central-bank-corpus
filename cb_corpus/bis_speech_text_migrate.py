"""`bis-speech-text [--write]`: re-print the stored HTML-only BIS speeches from
their speech text (TASK-74.1).

Before TASK-74.1 such a speech was printed to PDF from the live page, site
menu included. Its stored page (`html_path`, the fetched bytes) is kept, so
this command needs no network: per row it extracts the speech text
(storage.print_bis_speech) and replaces the PDF atomically. Dry run by
default: one `doc_id words` line per row, nothing written.

Rows: C1, a www.bis.org/speeches/ page (storage.is_bis_speech_row), with an
`html_path`. Statuses: `converted` / `would-convert`, `no-text` (no speech
text under Config.bis_speech_text_selector: row and files untouched),
`missing` (stored page not on disk), `error` (the page could not be read or
the print failed: the old PDF and the row are untouched, a re-run retries
it; also a stored page that no longer matches the row's `sha256`),
`skip-replaced` (`replace-artifact` put a real document there: left alone,
not a failure).

A converted (or would-be) row whose page has no occasion line under
Config.bis_speech_occasion_selector is printed without it, named on stderr
and also counted as `no-occasion`: not a failure, but many of them mean that
the BIS template changed.

The report line and any row update are written as each row is done, so a
run stopped half way still lists every PDF it replaced.

Every converted row appends `{"doc_id", "pdf_sha256", "extract", "at"}` to
`reports/bis_speech_text.jsonl`: the list of documents to re-embed. Chrome
PDFs are not byte-stable, so each `--write` adds a line per row again; a
consumer takes the last line per doc_id. A row still `text/html` (an old
failed render) gets `mime_type`/`local_path` pointed at the new PDF. Every
converted row gets `local_sha256`, the new PDF's hash (removed when the PDF
cannot be read back: the old value would name a file that is gone).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import sys
from typing import Optional

from .config import Config
from .htmlpdf import find_chrome
from .models import URL_KEY
from .sources.bis_speech_text import (MARKER, SpeechTextMissing, speech_occasion,
                                      speech_text_document)
from .storage import (is_bis_speech_row, iter_manifest_rows, merge_rows_locked,
                      print_bis_speech, speech_words)

REPORT_NAME = "bis_speech_text.jsonl"
STATUSES = ("converted", "would-convert", "no-text", "missing", "error", "skip-replaced")
#: Counted on top of the row's own status (converted / would-convert).
NO_OCCASION = "no-occasion"


def _count_no_occasion(counts: dict[str, int], doc_id: Optional[str], cfg: Config) -> None:
    counts[NO_OCCASION] += 1
    print(f"[bis-speech-text] {NO_OCCASION} {doc_id}: nothing under "
          f"{cfg.bis_speech_occasion_selector!r}, printed without the line",
          file=sys.stderr, flush=True)


def migrate_speech_text(cfg: Optional[Config] = None, *, write: bool = False) -> dict[str, int]:
    cfg = cfg or Config()
    if write and find_chrome() is None:
        raise RuntimeError("no Chrome / Chromium binary found")
    counts = {s: 0 for s in (*STATUSES, NO_OCCASION)}
    report = cfg.reports_dir / REPORT_NAME
    for row in list(iter_manifest_rows(cfg)):
        url = row.get(URL_KEY) or ""
        if not (row.get("html_path") and is_bis_speech_row(row.get("doc_type"), url)):
            continue
        doc_id = row.get("doc_id")
        page_path = cfg.resolve_stored_path(row["html_path"])
        if page_path is None or not page_path.is_file():
            counts["missing"] += 1
            print(f"[bis-speech-text] missing {doc_id}: {row['html_path']}",
                  file=sys.stderr, flush=True)
            continue
        try:
            page = page_path.read_bytes()
        except OSError as exc:
            counts["error"] += 1
            print(f"[bis-speech-text] error {doc_id}: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)
            continue
        if row.get("sha256") and hashlib.sha256(page).hexdigest() != row["sha256"]:
            if row.get("artifact_replaced"):
                counts["skip-replaced"] += 1
                print(f"[bis-speech-text] skip-replaced {doc_id}: artifact replaced",
                      file=sys.stderr, flush=True)
            else:
                counts["error"] += 1
                print(f"[bis-speech-text] error {doc_id}: stored page does not match "
                      f"sha256 (damaged or rewritten?)", file=sys.stderr, flush=True)
            continue
        title, date_text = row.get("title") or "", row.get("date") or ""
        if not write:
            try:
                occasion = speech_occasion(page, selector=cfg.bis_speech_occasion_selector,
                                           text_selector=cfg.bis_speech_text_selector)
                doc = speech_text_document(page, title=title, occasion=occasion,
                                           date_text=date_text,
                                           selector=cfg.bis_speech_text_selector,
                                           min_words=cfg.bis_speech_min_words,
                                           source_url=url)
            except SpeechTextMissing as exc:
                counts["no-text"] += 1
                print(f"[bis-speech-text] no-text {doc_id}: {exc}", file=sys.stderr, flush=True)
                continue
            counts["would-convert"] += 1
            print(f"{doc_id} {speech_words(doc)}", flush=True)
            if not occasion:
                _count_no_occasion(counts, doc_id, cfg)
            continue
        local = cfg.resolve_stored_path(row.get("local_path"))
        pdf_path = (local if local is not None and local.suffix == ".pdf"
                    else page_path.with_suffix(".pdf"))
        try:
            words, occasion = print_bis_speech(page, pdf_path, cfg, title=title,
                                               date_text=date_text, url=url,
                                               label="bis-speech-text")
        except SpeechTextMissing as exc:
            counts["no-text"] += 1
            print(f"[bis-speech-text] no-text {doc_id}: {exc}", file=sys.stderr, flush=True)
            continue
        except Exception as exc:  # noqa: BLE001 - counted and named
            counts["error"] += 1
            print(f"[bis-speech-text] error {doc_id}: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)
            continue
        counts["converted"] += 1
        print(f"{doc_id} {words}", flush=True)
        # The PDF is replaced: list it FIRST, so nothing after this point can
        # leave a replaced PDF out of the re-embedding list.
        try:
            pdf_sha: Optional[str] = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
        except OSError:
            pdf_sha = None
        report.parent.mkdir(parents=True, exist_ok=True)
        with report.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "doc_id": doc_id, "pdf_sha256": pdf_sha, "extract": MARKER,
                "at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
            }) + "\n")
        if not occasion:
            _count_no_occasion(counts, doc_id, cfg)
        new_local = cfg.stored_path(pdf_path)

        def merge(r, _p=new_local, _sha=pdf_sha):
            before = dict(r)
            r["mime_type"], r["local_path"] = "application/pdf", _p
            if _sha:
                r["local_sha256"] = _sha
            else:
                r.pop("local_sha256", None)
            return r != before
        merge_rows_locked(cfg, {row.get("source_code") or row.get("bank_code"): {doc_id: merge}})
    return counts


def exit_code(counts: dict[str, int]) -> int:
    """0 when every matching row was converted (or would be), else 3."""
    return 3 if counts["no-text"] or counts["missing"] or counts["error"] else 0
    # skip-replaced is not a failure: that row's artifact is a real document.
