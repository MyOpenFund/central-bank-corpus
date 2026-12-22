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
`missing` (stored page not on disk), `error` (the print failed: the old PDF
and the row are untouched, a re-run retries it).

Every converted row appends `{"doc_id", "pdf_sha256", "extract", "at"}` to
`reports/bis_speech_text.jsonl`: the list of documents to re-embed. Chrome
PDFs are not byte-stable, so each `--write` adds a line per row again; a
consumer takes the last line per doc_id. A row still `text/html` (an old
failed render) gets `mime_type`/`local_path` pointed at the new PDF.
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
from .sources.bis_speech_text import MARKER, SpeechTextMissing, speech_text_document
from .storage import (is_bis_speech_row, iter_manifest_rows, merge_rows_locked,
                      print_bis_speech, speech_words)

REPORT_NAME = "bis_speech_text.jsonl"
STATUSES = ("converted", "would-convert", "no-text", "missing", "error")


def migrate_speech_text(cfg: Optional[Config] = None, *, write: bool = False) -> dict[str, int]:
    cfg = cfg or Config()
    if write and find_chrome() is None:
        raise RuntimeError("no Chrome / Chromium binary found")
    counts = {s: 0 for s in STATUSES}
    merges: dict[str, dict] = {}
    report_lines: list[str] = []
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
        page = page_path.read_bytes()
        title, date_text = row.get("title") or "", row.get("date") or ""
        if not write:
            try:
                doc = speech_text_document(page, title=title, date_text=date_text,
                                           selector=cfg.bis_speech_text_selector,
                                           min_words=cfg.bis_speech_min_words,
                                           source_url=url)
            except SpeechTextMissing as exc:
                counts["no-text"] += 1
                print(f"[bis-speech-text] no-text {doc_id}: {exc}", file=sys.stderr, flush=True)
                continue
            counts["would-convert"] += 1
            print(f"{doc_id} {speech_words(doc)}", flush=True)
            continue
        local = cfg.resolve_stored_path(row.get("local_path"))
        pdf_path = (local if local is not None and local.suffix == ".pdf"
                    else page_path.with_suffix(".pdf"))
        try:
            words = print_bis_speech(page, pdf_path, cfg, title=title, date_text=date_text,
                                     url=url, label="bis-speech-text")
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
        report_lines.append(json.dumps({
            "doc_id": doc_id,
            "pdf_sha256": hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
            "extract": MARKER,
            "at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        }))
        new_local = cfg.stored_path(pdf_path)
        if row.get("mime_type") != "application/pdf" or row.get("local_path") != new_local:
            def merge(r, _p=new_local):
                r["mime_type"], r["local_path"] = "application/pdf", _p
                return True
            merges.setdefault(row.get("source_code") or row.get("bank_code"), {})[doc_id] = merge
    if merges:
        merge_rows_locked(cfg, merges)
    if report_lines:
        cfg.reports_dir.mkdir(parents=True, exist_ok=True)
        with (cfg.reports_dir / REPORT_NAME).open("a", encoding="utf-8") as fh:
            fh.write("\n".join(report_lines) + "\n")
    return counts


def exit_code(counts: dict[str, int]) -> int:
    """0 when every matching row was converted (or would be), else 3."""
    return 3 if counts["no-text"] or counts["missing"] or counts["error"] else 0
