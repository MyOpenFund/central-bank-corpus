"""`local-sha256`: fill the hash of the stored file on the rows made by a conversion.

A web page printed to PDF keeps the page's hash in `sha256` (what the bank
served); its own hash is `local_sha256`, which a reader compares with the file
at `local_path`. Every conversion writes it since December 2026
(`storage.save`, `convert-html`, `retry-html`, `bis-speech-text`,
`replace-artifact`); this command fills it on the rows stored before, from the
files on disk. No network.

What a filled hash says: this is the file found at `local_path` on the day of
the run, and it passed the PDF check. It does not prove that the file is the
conversion of the page `sha256` names: nothing recorded it when it was made.
Where the corpus did record a hash (below, `other-file`), it is compared.

In scope: rows whose `mime_type` is application/pdf and whose `html_path` is
set and is not their `local_path` (the sign of a conversion), plus any row
that already carries a `local_sha256`, to check it. A `text/html` row is stored
as fetched, whatever its `html_path`.

Outcomes, one CSV line per row in scope:

* `would-fill` / `filled`: only `local_sha256` is added to the row;
* `already-set`: the stored hash is the file's;
* `as-fetched`: no hash needed, the file is the one `sha256` names
  (`replace-artifact replace` put a real document there);
* `differs`: the stored `local_sha256` is not the file's hash. Reported, never
  overwritten: the file or the row is wrong, and the hash cannot say which;
* `damaged`: `replace-artifact` stored a real document there and the file no
  longer hashes to `sha256`. Nothing filled, it would vouch for a wrong file;
* `other-file`: a conversion recorded the hash of the PDF it made, and the file
  is another one. The record is the last `artifact_replaced` entry's
  `to_sha256` or, for a BIS speech, the row's last `pdf_sha256` in
  `reports/bis_speech_text.jsonl`, whichever is later. Nothing filled;
* `missing`, `empty`, `unreadable`, `bad-pdf` (fails the content check of a
  download, see pdfcheck): no hash is recorded for such a file;
* `row-changed`: another writer changed the row while its file was hashed.

All but the first three leave a row to look at (exit 3, FAILURES). Each bank is
written as soon as its files are hashed: the rows are re-read under the
manifest's sidecar lock and the file replaced atomically
(`storage.merge_rows_locked`). The report is opened before the first write and
gets a bank's lines once that bank is done, so a stopped run has listed the
banks it wrote. A second run finds nothing to do.
"""
from __future__ import annotations

import csv
import hashlib
import json
import sys
from collections import Counter
from typing import Optional

from .bis_speech_text_migrate import REPORT_NAME as BIS_REPORT
from .config import Config
from .models import SOURCE_KEY, URL_KEY
from .pdfcheck import check_pdf_bytes
from .storage import is_bis_speech_row, iter_manifest_rows, merge_rows_locked

CSV_FIELDS = ("doc_id", "bank", "doc_type", "outcome", "file_sha256", "stored_local_sha256",
              "sha256", "local_path", "html_path", "detail")
FAILURES = ("differs", "damaged", "other-file", "missing", "empty", "unreadable", "bad-pdf",
            "row-changed")
#: What must not have moved between the hashing and the write.
_WATCHED = ("local_path", "html_path", "mime_type", "sha256", "local_sha256")


def is_converted(row: dict) -> bool:
    """Is the row's stored file a PDF made from the page at `html_path`?"""
    page = row.get("html_path")
    return bool(page and row.get("local_path") and page != row["local_path"]
                and (row.get("mime_type") or "").lower() == "application/pdf")


def _last_swap(row: dict) -> dict:
    """The row's last `artifact_replaced` entry (a legacy single dict too), or {}."""
    history = row.get("artifact_replaced") or []
    last = history if isinstance(history, dict) else (history or [{}])[-1]
    return last if isinstance(last, dict) else {}


def _holds_a_replacement(row: dict) -> bool:
    """Did `replace-artifact replace` put the current file there? It keeps
    `html_path` and sets `sha256` to the new file's; its history entry is the
    only kind without an `action`."""
    last = _last_swap(row)
    return bool(last) and not last.get("action")


def _speech_prints(cfg: Config) -> dict[str, dict]:
    """doc_id -> its last line in the `bis-speech-text` report ({} without the
    file). A line that cannot be read is named on stderr and skipped."""
    path = cfg.reports_dir / BIS_REPORT
    out: dict[str, dict] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return out
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
            out[entry["doc_id"]] = entry
        except (ValueError, KeyError, TypeError):
            print(f"[local-sha256] WARNING: {BIS_REPORT}:{n} is not a report line, skipped",
                  file=sys.stderr, flush=True)
    return out


def _recorded(row: dict, prints: dict[str, dict]) -> tuple[str, str]:
    """(hash, where it is recorded) of the PDF the last conversion made, ("", "")
    when none is on record. The later of the two records counts: each
    conversion replaces the file of the one before."""
    swap = _last_swap(row)
    records = [(str(swap.get("at") or "")[:19], swap.get("to_sha256"),
                "the last artifact_replaced entry")] if swap else []
    printed = prints.get(row["doc_id"])
    if printed and is_bis_speech_row(row.get("doc_type"), row.get(URL_KEY) or ""):
        records.append((str(printed.get("at") or "")[:19], printed.get("pdf_sha256"), BIS_REPORT))
    _, sha256, where = max(records, key=lambda r: r[0], default=("", "", ""))
    return (sha256, where) if sha256 else ("", "")


def _check(row: dict, cfg: Config, prints: dict[str, dict]) -> tuple[str, str, str]:
    """(outcome, hash of the file or "", detail) for a row in scope."""
    path = cfg.resolve_stored_path(row.get("local_path"))
    if path is None:
        return "missing", "", "no local_path"
    try:
        body = path.read_bytes()
    except FileNotFoundError:
        return "missing", "", ""
    except OSError as exc:
        return "unreadable", "", f"{type(exc).__name__}: {exc}"
    if not body:
        return "empty", "", ""
    found = hashlib.sha256(body).hexdigest()
    if (row.get("mime_type") or "").lower() == "application/pdf":
        problem = check_pdf_bytes(body, min_bytes=cfg.min_pdf_bytes,
                                  require_eof=cfg.pdf_require_eof)
        if problem:
            return "bad-pdf", found, problem
    stored = row.get("local_sha256")
    if stored:
        return ("already-set" if stored == found else "differs"), found, ""
    if found == row.get("sha256"):
        return "as-fetched", found, ""
    if _holds_a_replacement(row):
        return "damaged", found, "a replaced artifact that does not hash to sha256"
    recorded, where = _recorded(row, prints)
    if recorded and recorded != found:
        return "other-file", found, f"{where} recorded {recorded}"
    return "would-fill", found, ""


def _line(row: dict, bank: str, outcome: str, found: str, detail: str) -> dict:
    return {"doc_id": row["doc_id"], "bank": bank, "doc_type": row.get("doc_type"),
            "outcome": outcome, "file_sha256": found,
            "stored_local_sha256": row.get("local_sha256") or "",
            "sha256": row.get("sha256") or "", "local_path": row.get("local_path") or "",
            "html_path": row.get("html_path") or "", "detail": detail}


def _fill(cfg: Config, bank: str, rows: list[dict], lines: list[dict]) -> None:
    """Write the would-fill lines of one bank; their outcome becomes `filled`,
    or `row-changed` when no row of the manifest is still the one hashed. Two
    rows under one doc_id are told apart by what _WATCHED holds."""
    todo: dict[str, list[tuple[dict, dict]]] = {}
    for row, line in zip(rows, lines):
        if line["outcome"] == "would-fill":
            line["outcome"] = "row-changed"
            todo.setdefault(row["doc_id"], []).append((row, line))

    def fill(waiting: list[tuple[dict, dict]]):
        def merge(row: dict) -> bool:
            for seen, line in waiting:
                if line["outcome"] != "filled" and all(row.get(k) == seen.get(k)
                                                       for k in _WATCHED):
                    row["local_sha256"] = line["file_sha256"]
                    line["outcome"] = "filled"
                    return True
            return False
        return merge

    if todo:
        merge_rows_locked(cfg, {bank: {did: fill(x) for did, x in todo.items()}})


def run_local_sha256(cfg: Config, *, write: bool = False,
                     bank_codes: Optional[list[str]] = None, csv_path=None) -> dict:
    """Check every row in scope, fill with `write`, write the report CSV;
    returns the summary (`counts` per outcome, `by_bank` the same per bank)."""
    by_bank: dict[str, list[dict]] = {}
    for row in iter_manifest_rows(cfg):
        if ((not bank_codes or row[SOURCE_KEY] in bank_codes)
                and (is_converted(row) or row.get("local_sha256"))):
            by_bank.setdefault(row[SOURCE_KEY], []).append(row)
    prints = _speech_prints(cfg)
    out = csv_path or cfg.reports_dir / "local_sha256.csv"
    cfg.reports_dir.mkdir(parents=True, exist_ok=True)
    per_bank: dict[str, dict[str, int]] = {}
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        w.writeheader()
        for bank in sorted(by_bank):
            lines = [_line(row, bank, *_check(row, cfg, prints)) for row in by_bank[bank]]
            if write:
                _fill(cfg, bank, by_bank[bank], lines)
            w.writerows(lines)
            fh.flush()
            per_bank[bank] = dict(Counter(x["outcome"] for x in lines))
    counts: Counter = Counter()
    for c in per_bank.values():
        counts.update(c)
    return {"dry_run": not write, "counts": dict(counts), "by_bank": per_bank,
            "csv_path": str(out)}
