"""Rows that share one document URL, and the plan that retires the extras.

`DocRecord.doc_id` hashes the RAW `document_url`, while the known-URL indexes
compare it after `storage.normalize_url` (duplicate slashes in the path
collapsed, #14). Two spellings of one URL therefore gave two rows before the
indexes learned to normalise (2026-08) -- and later through RePEc, which did
not ask whether a PDF URL was known (fixed in `pipeline._KnownUrlFilter`).
TASK-78 found 58 such pairs in the ECB manifest.

`find_url_duplicates(cfg)` reads every manifest and returns one `UrlGroup`
per normalised `document_url` held by two or more doc_ids (`alt_urls` do not
count: they are no identity). In each group one row is kept, by the first rule
that names exactly one row:

* `single-slash`: the row whose `document_url` is already in normalised form
  (the spelling discovery uses today);
* `bank-site`: the row found on the bank's own site (`provenance` bank_site),
  over a RePEc or BIS-index copy.

When no rule decides, or the rows differ in bank or doc type (one URL filed
twice: which filing is right is a judgement), the group is `undecided`:
reported, never planned.

`write_report` writes one CSV line per row of every group;
`write_plan` writes a `replace-artifact` plan (`doc_id,action,candidates,note`)
with one `retire,duplicate-of:<kept doc_id>` line per other row. Read-only:
the plan is run (dry run first) by `replace-artifact --plan`.
"""
from __future__ import annotations

import csv
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .config import Config
from .models import SOURCE_KEY, URL_KEY
from .storage import iter_manifest_rows, normalize_url

REPORT_COLUMNS = ("url", "doc_id", "bank_code", "doc_type", "role", "rule", "document_url",
                  "provenance", "date", "title")


@dataclass
class UrlGroup:
    url: str                                   # the normalised document_url
    rows: list[dict] = field(default_factory=list)
    keep: Optional[str] = None
    rule: str = "undecided"

    @property
    def retire(self) -> list[str]:
        if self.keep is None:
            return []
        return [r["doc_id"] for r in self.rows if r["doc_id"] != self.keep]


def _choose(rows: list[dict]) -> tuple[Optional[str], str]:
    if (len({r.get(SOURCE_KEY) for r in rows}) > 1
            or len({r.get("doc_type") for r in rows}) > 1):
        return None, "undecided"         # which bank or type is right: no rule here
    single = [r for r in rows if r[URL_KEY] == normalize_url(r[URL_KEY])]
    if len(single) == 1:
        return single[0]["doc_id"], "single-slash"
    native = [r for r in rows if r.get("provenance") == "bank_site"]
    if len(native) == 1:
        return native[0]["doc_id"], "bank-site"
    return None, "undecided"


def find_url_duplicates(cfg: Config) -> list[UrlGroup]:
    """Every normalised document_url held by two or more doc_ids, sorted by URL.
    A doc_id repeated in the manifests counts once (that is another defect,
    which replace-artifact refuses to touch)."""
    by: dict[str, dict[str, dict]] = defaultdict(dict)
    for row in iter_manifest_rows(cfg):
        url, did = row.get(URL_KEY), row.get("doc_id")
        if isinstance(url, str) and url and did:
            by[normalize_url(url)].setdefault(did, row)
    groups = []
    for url in sorted(by):
        rows = list(by[url].values())
        if len(rows) < 2:
            continue
        keep, rule = _choose(rows)
        groups.append(UrlGroup(url=url, rows=rows, keep=keep, rule=rule))
    return groups


def write_report(groups: list[UrlGroup], path: Path) -> int:
    """One line per row of every group; returns the number of lines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=REPORT_COLUMNS)
        w.writeheader()
        for g in groups:
            for r in g.rows:
                role = ("undecided" if g.keep is None
                        else "keep" if r["doc_id"] == g.keep else "retire")
                w.writerow({"url": g.url, "doc_id": r["doc_id"],
                            "bank_code": r.get(SOURCE_KEY) or "",
                            "doc_type": r.get("doc_type") or "", "role": role, "rule": g.rule,
                            "document_url": r[URL_KEY], "provenance": r.get("provenance") or "",
                            "date": r.get("date") or "", "title": r.get("title") or ""})
                n += 1
    return n


def write_plan(groups: list[UrlGroup], path: Path) -> int:
    """The replace-artifact plan retiring every non-kept row of a decided
    group onto the kept one; returns the number of plan rows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["doc_id", "action", "candidates", "note"])
        for g in groups:
            for did in g.retire:
                w.writerow([did, "retire", f"duplicate-of:{g.keep}",
                            f"same document_url as {g.keep} ({g.rule}); url-duplicates"])
                n += 1
    return n
