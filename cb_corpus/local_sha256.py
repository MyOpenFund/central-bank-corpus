"""`local-sha256`: fill the hash of the stored file on the rows made by a conversion.

A web page printed to PDF keeps the page's hash in `sha256` (what the bank
served); its own hash is `local_sha256`, which a reader compares with the file
at `local_path`. Every conversion writes it since December 2026
(`storage.save`, `convert-html`, `retry-html`, `bis-speech-text`,
`replace-artifact`); this command fills it on the rows stored before, from the
files on disk. No network.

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
* `missing`, `empty`, `unreadable`, `bad-pdf` (fails the content check of a
  download, see pdfcheck): no hash is recorded for such a file;
* `row-changed`: another writer changed the row while its file was hashed.

All but the first three leave a row to look at (exit 3, FAILURES). Each bank is
written as soon as its files are hashed: the rows are re-read under the
manifest's sidecar lock and the file replaced atomically
(`storage.merge_rows_locked`). A second run finds nothing to do.
"""
from __future__ import annotations

import csv
import hashlib
from collections import Counter
from typing import Optional

from .config import Config
from .models import SOURCE_KEY
from .pdfcheck import check_pdf_bytes
from .storage import iter_manifest_rows, merge_rows_locked

CSV_FIELDS = ("doc_id", "bank", "doc_type", "outcome", "file_sha256", "stored_local_sha256",
              "sha256", "local_path", "html_path", "detail")
FAILURES = ("differs", "damaged", "missing", "empty", "unreadable", "bad-pdf", "row-changed")
#: What must not have moved between the hashing and the write.
_WATCHED = ("local_path", "html_path", "mime_type", "sha256", "local_sha256")


def is_converted(row: dict) -> bool:
    """Is the row's stored file a PDF made from the page at `html_path`?"""
    page = row.get("html_path")
    return bool(page and row.get("local_path") and page != row["local_path"]
                and (row.get("mime_type") or "").lower() == "application/pdf")


def _holds_a_replacement(row: dict) -> bool:
    """Did `replace-artifact replace` put the current file there? It keeps
    `html_path` and sets `sha256` to the new file's; its history entry is the
    only kind without an `action`."""
    history = row.get("artifact_replaced") or []
    last = history if isinstance(history, dict) else (history[-1] if history else None)
    return isinstance(last, dict) and not last.get("action")


def _check(row: dict, cfg: Config) -> tuple[str, str, str]:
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
    return "would-fill", found, ""


def run_local_sha256(cfg: Config, *, write: bool = False,
                     bank_codes: Optional[list[str]] = None, csv_path=None) -> dict:
    """Check every row in scope, fill with `write`, write the report CSV;
    returns the summary (`counts` per outcome, `by_bank` the same per bank)."""
    by_bank: dict[str, list[dict]] = {}
    for row in iter_manifest_rows(cfg):
        if ((not bank_codes or row[SOURCE_KEY] in bank_codes)
                and (is_converted(row) or row.get("local_sha256"))):
            by_bank.setdefault(row[SOURCE_KEY], []).append(row)
    lines: list[dict] = []
    for bank in sorted(by_bank):
        todo: dict[str, tuple[dict, dict]] = {}
        for row in by_bank[bank]:
            outcome, found, detail = _check(row, cfg)
            line = {"doc_id": row["doc_id"], "bank": bank, "doc_type": row.get("doc_type"),
                    "outcome": outcome, "file_sha256": found,
                    "stored_local_sha256": row.get("local_sha256") or "",
                    "sha256": row.get("sha256") or "", "local_path": row.get("local_path") or "",
                    "html_path": row.get("html_path") or "", "detail": detail}
            lines.append(line)
            if outcome == "would-fill":
                todo[row["doc_id"]] = (row, line)
        if write and todo:
            for _, line in todo.values():
                line["outcome"] = "row-changed"

            def fill(seen: dict, line: dict):
                def merge(row: dict) -> bool:
                    if any(row.get(k) != seen.get(k) for k in _WATCHED):
                        return False
                    row["local_sha256"] = line["file_sha256"]
                    line["outcome"] = "filled"
                    return True
                return merge

            merge_rows_locked(cfg, {bank: {did: fill(*x) for did, x in todo.items()}})
    out = csv_path or cfg.reports_dir / "local_sha256.csv"
    cfg.reports_dir.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        w.writeheader()
        w.writerows(lines)
    per_bank: dict[str, Counter] = {}
    for x in lines:
        per_bank.setdefault(x["bank"], Counter())[x["outcome"]] += 1
    return {"dry_run": not write, "counts": dict(Counter(x["outcome"] for x in lines)),
            "by_bank": {b: dict(c) for b, c in sorted(per_bank.items())}, "csv_path": str(out)}
