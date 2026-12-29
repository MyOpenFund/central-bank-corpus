"""`fr-month-dates`: relabel stored Banque de France placeholder days as `month`.

The bank's legacy year pages show the 1st or the last day of a month where they
do not know the day. Until December 2026 their reader took a whole page at day
precision as soon as one paper had a real day, so rows of 2000, 2013, 2015 and
2016 were stored with a false exact day. New rows are read with the group rule
(`sources.bdf_wp.month_placeholders`); this command applies the SAME rule to
the rows already stored. No network.

In scope: fr D1 rows with `date_source` bank_site and `date_precision` day
whose date comes from the legacy pages: one of the row's URLs or pages is on
publications.banque-france.fr and none on the new site (www.banque-france.fr),
whose listing states its days and wins where both list a paper. Every other
bank_site row of the year is only context for the rule: a stated day counts as
a real day, a row already labelled `month` ends a run. A year page is one
calendar year, which is how the site cuts them.

The manifest holds what the page listed minus the papers whose date a guard or
another source decided, so a run is read over the papers present.

A relabelled row gets `date` on the 1st of its month and `date_precision`
month, nothing else: the year, and so `year`, never moves, and `doc_id`,
`document_url`, `local_path`, `sha256` do not depend on the day. Rows are
re-read under the manifest's sidecar lock and the file replaced atomically
(`storage.merge_rows_locked`); a row whose date changed in between is left
alone (`row-changed`, exit 3). A second run finds nothing to do.

The report lists every relabelled row, and as `kept-isolated` every in-scope
row on a 1st or a month end that no group covers (it keeps its day). The row
itself keeps no trace of its old day, so a report holding `relabelled` lines is
never overwritten: the next run writes its own beside it, `fr_month_dates-2.csv`.
"""
from __future__ import annotations

import csv
from collections import Counter
from datetime import date
from itertools import count
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from .config import Config
from .models import SOURCE_KEY, URL_KEY
from .sources.bdf_wp import (BDF_LEGACY, BDF_NEW, FIRST, END, MIN_PLACEHOLDER_RUN, MONTH, REAL,
                             day_kind, fr_wp_number, month_placeholders)
from .storage import iter_manifest_rows, merge_rows_locked

BANK = "fr"
CSV_FIELDS = ("doc_id", "number", "page_year", "old_date", "new_date", "old_precision",
              "new_precision", "group", "outcome", "document_url")
_LEGACY_HOST, _NEW_HOST = urlsplit(BDF_LEGACY).netloc, urlsplit(BDF_NEW).netloc


def _from_legacy_page(row: dict) -> bool:
    """Does the row's bank_site date come from a legacy year page?"""
    urls = [row.get(URL_KEY), row.get("source_url"), *(row.get("alt_urls") or []),
            *(row.get("alt_source_urls") or [])]
    hosts = {urlsplit(u).netloc.lower() for u in urls if u}
    return _LEGACY_HOST in hosts and _NEW_HOST not in hosts


def _number(row: dict) -> Optional[int]:
    """The paper number: from the RePEc page when the row has one (its number
    is the series' own), else from the PDF's file name."""
    source = row.get("source_url") or ""
    if "/bfr/banfra/" in source:
        return fr_wp_number(source)
    return fr_wp_number(row.get(URL_KEY) or "")


def plan_relabels(rows, min_run: int = MIN_PLACEHOLDER_RUN) -> list[dict]:
    """The report lines (CSV_FIELDS, `outcome` still would-relabel or
    kept-isolated) for the manifest `rows`, by year and paper number."""
    pages: dict[int, list[tuple[Optional[int], str, dict]]] = {}
    for row in rows:
        if (row.get(SOURCE_KEY) != BANK or row.get("doc_type") != "D1"
                or row.get("date_source") != "bank_site" or not row.get("date")):
            continue
        d = date.fromisoformat(row["date"])
        if row.get("date_precision") != "day":
            kind = MONTH
        else:
            kind = day_kind(d) if _from_legacy_page(row) else REAL
        pages.setdefault(d.year, []).append((_number(row), kind, row))
    out = []
    for year in sorted(pages):
        page = pages[year]
        groups = month_placeholders([(n, kind) for n, kind, _ in page], min_run)
        lines = []
        for (number, kind, row), group in zip(page, groups):
            if kind not in (FIRST, END):
                continue
            old = row["date"]
            lines.append({
                "doc_id": row["doc_id"], "number": number, "page_year": year, "old_date": old,
                "new_date": old[:8] + "01" if group else old, "old_precision": "day",
                "new_precision": "month" if group else "day",
                "group": f"{group}-{kind}" if group else "",
                "outcome": "would-relabel" if group else "kept-isolated",
                "document_url": row.get(URL_KEY) or ""})
        out += sorted(lines, key=lambda x: (x["number"] or 0, x["doc_id"]))
    return out


def _report_path(wanted: Path) -> Path:
    """`wanted`, or the first of `<stem>-2`, `<stem>-3`... that is not the
    report of a run that relabelled rows."""
    for n in count(1):
        path = wanted if n == 1 else wanted.with_name(f"{wanted.stem}-{n}{wanted.suffix}")
        if not path.is_file():
            return path
        with open(path, newline="", encoding="utf-8") as fh:
            if not any(x.get("outcome") == "relabelled" for x in csv.DictReader(fh)):
                return path


def run_fr_month_dates(cfg: Config, *, write: bool = False, csv_path=None,
                       min_run: int = MIN_PLACEHOLDER_RUN) -> dict:
    """Plan, apply with `write`, write the report CSV; returns the summary
    (`counts` per outcome, `by_year` for the relabelled rows, `csv_path`: the
    report written, see `_report_path`). Raises ValueError for a `min_run`
    below 2."""
    lines = plan_relabels(iter_manifest_rows(cfg), min_run)
    todo = {x["doc_id"]: x for x in lines if x["outcome"] == "would-relabel"}
    out = _report_path(Path(csv_path or cfg.reports_dir / "fr_month_dates.csv"))
    if write and todo:
        done: set[str] = set()

        def relabel(line: dict):
            def merge(row: dict) -> bool:
                if (row.get("date") != line["old_date"] or row.get("date_precision") != "day"
                        or row.get("date_source") != "bank_site"):
                    return False
                row["date"], row["date_precision"] = line["new_date"], "month"
                done.add(line["doc_id"])
                return True
            return merge

        merge_rows_locked(cfg, {BANK: {did: relabel(x) for did, x in todo.items()}})
        for did, line in todo.items():
            line["outcome"] = "relabelled" if did in done else "row-changed"
    cfg.reports_dir.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        w.writeheader()
        w.writerows(lines)
    by_year = Counter(x["page_year"] for x in lines if x["outcome"] in ("would-relabel",
                                                                       "relabelled"))
    return {"dry_run": not write, "min_run": min_run,
            "counts": dict(Counter(x["outcome"] for x in lines)),
            "by_year": {str(y): by_year[y] for y in sorted(by_year)}, "csv_path": str(out)}
