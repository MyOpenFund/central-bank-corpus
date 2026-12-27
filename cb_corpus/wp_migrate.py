"""WP v3 — migrate v2 RePEc-dated rows to native bank-site dates (dry-run report).

The v2 manifest dates every D1/D2 working paper ``YYYY-MM-01`` (RePEc's
Creation-Date is month-only). The native bank-site scrapers know the exact day.
This module joins native discovery against the existing manifest rows by a match
cascade and reports the proposed date upgrade per row:

    date -> exact bank-site day, date_precision="day", date_source="bank_site",
    + stamp repec_handle, + register the native URL in alt_urls.

``doc_id`` / ``sha256`` / ``local_path`` are never touched — the PDF on disk is
the same file; this is a pure metadata correction with zero downloads.

This is the **dry-run report** (stdout summary + CSV). It writes nothing to the
manifest. Applying the migration (``--write``) and flipping a bank to native-first
discovery are deliberate follow-up steps (see docs/IMPLEMENTATION_PLAN.md phase 3),
because the native scraper must not run in download mode before the join has
registered native URLs in ``alt_urls``.

Currently wired for ECB (foedb). Other banks plug in as their native scrapers land.
"""
from __future__ import annotations

import csv
import re
import statistics
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date
from typing import Iterable, Optional
from urllib.parse import unquote

from .config import Config
from .http import Fetcher
from .models import SOURCE_KEY, URL_KEY
from .sources.ecb_foedb import discover_ecb_wp, ecb_wp_number, repec_ecb_number
from .sources.fed_wp import discover_fed_wp, fed_key_from_url, fed_key_from_handle
from .sources.boj_wp import discover_boj_wp, boj_code
from .sources.boe_wp import discover_boe_wp, boe_slug
from .sources.buba_wp import discover_buba_wp, de_blob_key, de_handle_key
from .sources.bdf_wp import discover_fr_wp, fr_wp_number
from .sources.riksbank_wp import discover_riksbank_wp, se_url_number, se_handle_number
from .storage import Storage

# Native discovery per bank. doc_type ∈ {D1, D2}; returns DocRecords with day dates.
_NATIVE = {
    "ecb": discover_ecb_wp,
    "us": discover_fed_wp,
    "jp": discover_boj_wp,
    "gb": discover_boe_wp,
    "de": discover_buba_wp,
    "fr": discover_fr_wp,
    "se": discover_riksbank_wp,
}
# Per-bank join-key extractors: (document_url -> key) and (source_url/handle -> key).
# Native records and manifest rows are matched on equality of these keys. Banks
# whose manifest rows carry neither a usable number nor URL (de = EconStor copies)
# lean on the exact-normalized-title tier in build_report().
_KEY_FROM_PDF = {
    "ecb": ecb_wp_number,
    "us": fed_key_from_url,
    "jp": boj_code,                # paper code works from both the PDF URL and the handle
    "gb": boe_slug,                # BoE WP numbers aren't in the URL — match on the slug
    "de": de_blob_key,             # DP number from the Bundesbank blob filename
    "fr": fr_wp_number,            # WP number is the first digit run in the filename
    "se": se_url_number,           # WP number from any Riksbank filename era
}
_KEY_FROM_HANDLE = {
    "ecb": repec_ecb_number,
    "us": fed_key_from_handle,
    "jp": boj_code,
    "gb": lambda h: None,          # RePEc handle (boe:boeewp:NNNN) has no slug
    "de": de_handle_key,           # DP number from zbw:bubdps:{NN}{YYYY} (None if global id)
    "fr": fr_wp_number,            # same rule reads the IDEAS URL's basename (.../{NUM}.html)
    "se": se_handle_number,        # WP number from hhs:rbnkwp:NNNN / the IDEAS URL
}

# Banks whose join key is a paper NUMBER (an int or a tuple holding the
# number): a title-tier match there must agree with the row's number (rule 5
# below). gb keys are page slugs, which drift -- that drift is why the title
# tier exists -- so gb keeps the title-only rule.
_KEY_IS_NUMBER = {"ecb", "us", "jp", "de", "fr", "se"}


@dataclass(frozen=True)
class MigrateGuards:
    """When a native date may be wrong for the text we hold, keep the row's
    date (TASK-82; dates feed a point-in-time RAG, so a date that is too late
    or too early for the stored text is a data fault). Each guard is a
    parameter (CLI flags on ``wp-migrate``); ``None`` turns a day limit off.

    - ``keep_pdf_meta_day``: a day read from the PDF's own /CreationDate
      (``date_source == "pdf_meta"``, ``date_precision == "day"``, written by
      ``wp-dates``) is kept. Reason ``pdf-meta-day``.
    - ``revised_pattern``: a revision marker in the row's or the native
      record's file name (``revised``, ``updated``, ``_v2``, ``_Rev``). The
      Riksbank listing dates a revised file sometimes at the revision,
      sometimes at the first publication, and fr WP779's ``wp779_-_v2.pdf``
      is dated a month after the original was online, so neither date is
      safe. Reason ``revised-file``.
    - ``upload_folder_pattern`` / ``max_upload_gap_months``: the stored
      file's upload month, read from its URL (fr ``/system/files/YYYY-MM/``),
      more than this many months away from the native date. Later: the
      stored text is a later upload than the date (fr WP1013_0, uploaded
      2026-06, dated 2025-10-03). Earlier: the file was online before the
      native date, a re-upload date (WP988, stored from 2025-03, dated
      2025-07-28). Reason ``upload-month``.
    - ``max_later_days``: a move later than this is a site re-upload date
      (fr wp746-762 -> 2022-12-05, WP592 2016 -> 2025-09-22). Reason
      ``later>{N}d``.
    - ``seq_window`` / ``seq_min_neighbours`` / ``seq_max_days``: for banks
      whose key is an int paper number, a native date later than the median
      native date of the next ``seq_window`` numbers (at least
      ``seq_min_neighbours`` of them dated) by more than ``seq_max_days`` is
      a re-upload too (fr WP874: 2022-12-12 while WP875-880 are June-July 2022).
      Reason ``out-of-sequence``.
    - ``max_earlier_days``: a move earlier than this is flagged for a look,
      not applied. Reason ``earlier>{N}d``.
    - ``title_needs_native_number``: banks where a title-tier match is
      refused when the native file name carries no number to check (fr, se:
      the number is always in the name, so its absence means another file).
      Elsewhere (us appendix PDFs) only a different number refuses.
    - ``exclude_doc_ids``: rows the migration leaves alone entirely (no date,
      no handle, no alt URL). Empty by default; read from ``--exclude FILE``.
    """
    keep_pdf_meta_day: bool = True
    revised_pattern: Optional[str] = (
        r"revised|updated|(?:^|[-_ ])v\d{1,2}(?:[-_. ]|$)|[-_ ]rev(?:[-_. ]|$)")
    upload_folder_pattern: Optional[str] = r"/system/files/(\d{4})-(\d{2})/"
    max_upload_gap_months: Optional[int] = 1
    max_later_days: Optional[int] = 365
    max_earlier_days: Optional[int] = 31
    seq_window: int = 6
    seq_min_neighbours: int = 4
    seq_max_days: Optional[int] = 150
    title_needs_native_number: frozenset = frozenset({"fr", "se"})
    exclude_doc_ids: frozenset = frozenset()


def _title_keys_agree(bank: str, row_key, native_key) -> bool:
    """Do a row's and a native record's keys name the same paper? Equality,
    except de, whose key is (number, year): the row's year comes from the
    RePEc handle and the native one from the file's date, so a paper filed
    at the turn of the year differs by one year (DP 57/2018 is
    ``2019-01-28-dkp-57-data.pdf``)."""
    if native_key == row_key:
        return True
    if bank == "de" and isinstance(row_key, tuple) and isinstance(native_key, tuple):
        return row_key[0] == native_key[0] and abs(row_key[1] - native_key[1]) <= 1
    return False


def read_exclude_file(path: str) -> frozenset:
    """doc_ids from an exclude file: one per line, ``#`` starts a comment,
    blank lines ignored."""
    ids = set()
    with open(path) as fh:
        for line in fh:
            line = line.split("#", 1)[0].strip()
            if line:
                ids.add(line)
    return frozenset(ids)


def _basename(url: str) -> str:
    return unquote(url or "").rstrip("/").rsplit("/", 1)[-1]


def _as_date(s) -> Optional[date]:
    try:
        return date.fromisoformat(str(s)[:10]) if s else None
    except ValueError:
        return None


def _sequence_medians(native_dates: dict, guards: MigrateGuards) -> dict:
    """{int key: median native date ordinal of the NEXT ``seq_window``
    numbers} for keys with at least ``seq_min_neighbours`` of them dated.
    Only the following numbers: a paper is not published long after the
    papers numbered after it, while a two-sided window is skewed wherever
    papers bunch (fr WP113, 2004-09, between Feb-Apr and Sep-Dec papers)."""
    keys = sorted(native_dates)
    out = {}
    for k in keys:
        near = [native_dates[j].toordinal() for j in keys
                if k < j <= k + guards.seq_window]
        if len(near) >= guards.seq_min_neighbours:
            out[k] = statistics.median(near)
    return out


def date_guards(row: dict, native, native_key, seq_median: dict,
                guards: MigrateGuards) -> list[str]:
    """Reasons to keep `row`'s date rather than take `native.date` (empty
    list: apply). See :class:`MigrateGuards`."""
    reasons: list[str] = []
    if (guards.keep_pdf_meta_day and row.get("date_source") == "pdf_meta"
            and row.get("date_precision") == "day"):
        reasons.append("pdf-meta-day")
    old, new = _as_date(row.get("date")), native.date
    if new is None or old == new:
        return reasons
    if guards.revised_pattern and any(
            re.search(guards.revised_pattern, _basename(u), re.I)
            for u in (row.get(URL_KEY), native.document_url)):
        reasons.append("revised-file")
    if guards.upload_folder_pattern and guards.max_upload_gap_months is not None:
        m = re.search(guards.upload_folder_pattern, row.get(URL_KEY) or "")
        if m:
            gap = abs((int(m.group(1)) * 12 + int(m.group(2))) - (new.year * 12 + new.month))
            if gap > guards.max_upload_gap_months:
                reasons.append("upload-month")
    if old is not None:
        delta = (new - old).days
        if guards.max_later_days is not None and delta > guards.max_later_days:
            reasons.append(f"later>{guards.max_later_days}d")
    if (guards.seq_max_days is not None and isinstance(native_key, int)
            and native_key in seq_median
            and new.toordinal() - seq_median[native_key] > guards.seq_max_days):
        reasons.append("out-of-sequence")
    if old is not None:
        if guards.max_earlier_days is not None and -delta > guards.max_earlier_days:
            reasons.append(f"earlier>{guards.max_earlier_days}d")
    return reasons


_IDEAS_PATH = re.compile(r"/p/([^/]+)/([^/]+)/([^/.]+)")


def repec_handle_from_source_url(url: str) -> str:
    """IDEAS paper URL -> RePEc handle, e.g.
    https://ideas.repec.org/p/ecb/ecbwps/20253124.html -> RePEc:ecb:ecbwps:20253124
    """
    m = _IDEAS_PATH.search(url or "")
    return f"RePEc:{m.group(1)}:{m.group(2)}:{m.group(3)}" if m else ""


def match_key_url(u: str) -> str:
    """FUZZY match key for joining a manifest row to a native record during the
    WP migration / repec-check: drop scheme, the ECB ``~hash`` segment, case,
    and collapse doubled slashes (manifest rows carry ``//pub`` from RePEc/RSS).

    Not an identity: two different documents can share a key. Never use it for
    the known-URL indexes or dedup -- that is ``storage.normalize_url`` (which
    only collapses duplicate path slashes, because scheme/case/etc. can change
    what a server returns). See also ``c2_migrate.match_key_url``."""
    u = (u or "").strip().lower()
    u = re.sub(r"^https?://", "", u)
    u = re.sub(r"~[0-9a-z]+", "", u)
    u = re.sub(r"/{2,}", "/", u)
    return u


def normalize_title(s: str) -> str:
    """Canonicalise a title for an EXACT dedup match (the rule in
    docs/REPEC_AS_CHECK.md): lowercase, strip accents, non-alphanumeric runs ->
    single space, trimmed. Only EXACT normalized equality is ever auto-acted."""
    import unicodedata
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _row_key(bank: str, row: dict):
    """(doc_type, number) join key for a manifest row: from document_url, else handle."""
    return (_KEY_FROM_PDF[bank](row.get(URL_KEY) or "")
            or _KEY_FROM_HANDLE[bank](row.get("source_url") or ""))


def build_report(bank: str, fetcher: Fetcher,
                 manifest_rows: Iterable[dict],
                 guards: Optional[MigrateGuards] = None,
                 native_records: Optional[Iterable] = None) -> tuple[dict, list[dict]]:
    """Join native records against manifest D1/D2 rows for `bank`.

    Returns (summary_counts, change_rows). Each change row describes one matched
    manifest document and the metadata rewrite that the migration would apply.
    A change whose native date trips a guard (see :class:`MigrateGuards`)
    keeps the row's date (``date_from_native`` False, reasons in
    ``date_guard``) and still registers the handle and native URL.
    `native_records` replaces live discovery (offline re-runs, tests).
    """
    guards = guards or MigrateGuards()
    # Index native discovery by join key, by normalized URL, and by normalized
    # title (the title index keeps only UNAMBIGUOUS titles — see below).
    key_from_pdf = _KEY_FROM_PDF[bank]
    native_by_key: dict = {}
    native_by_url: dict = {}
    title_recs: dict = {}
    native_dates: dict = {}
    records = native_records if native_records is not None else _NATIVE[bank](fetcher)
    for rec in records:
        key = key_from_pdf(rec.document_url)
        if key is not None:
            native_by_key.setdefault(key, rec)
            if isinstance(key, int) and rec.date is not None:
                native_dates.setdefault(key, rec.date)
        native_by_url.setdefault(match_key_url(rec.document_url), rec)
        t = normalize_title(rec.title)
        if t:
            title_recs.setdefault(t, []).append(rec)
    # An exact normalized title is safe to match ONLY when it is unique in the
    # native set (otherwise we can't tell which paper it is).
    native_by_title = {t: recs[0] for t, recs in title_recs.items() if len(recs) == 1}
    seq_median = _sequence_medians(native_dates, guards) if guards.seq_max_days is not None else {}

    summary = {"native_total": len(native_by_url), "manifest_total": 0,
               "matched_key": 0, "matched_url": 0, "matched_title": 0,
               "already_day": 0, "unmatched_manifest": 0,
               "title_number_mismatch": 0, "excluded": 0}
    guard_counts: Counter = Counter()
    matched_native_urls: set = set()
    changes: list[dict] = []

    for row in manifest_rows:
        if row.get(SOURCE_KEY) != bank or row.get("doc_type") not in ("D1", "D2"):
            continue
        summary["manifest_total"] += 1
        if row.get("doc_id") in guards.exclude_doc_ids:
            summary["excluded"] += 1
            continue
        key = _row_key(bank, row)
        native = native_by_key.get(key) if key is not None else None
        match_type = "key" if native is not None else ""
        if native is None:
            native = native_by_url.get(match_key_url(row.get(URL_KEY) or ""))
            match_type = "url" if native is not None else ""
        if native is None:
            native = native_by_title.get(normalize_title(row.get("title") or ""))
            match_type = "title" if native is not None else ""
            # Rule 5: a title match must agree with the row's paper number
            # (wp869 "Update of MAPI" is not dt-637). A row with no number
            # (de EconStor copies) keeps the title-only rule.
            native_key = key_from_pdf(native.document_url) if native is not None else None
            if (native is not None and bank in _KEY_IS_NUMBER and key is not None
                    and (not _title_keys_agree(bank, key, native_key)
                         if native_key is not None
                         else bank in guards.title_needs_native_number)):
                summary["title_number_mismatch"] += 1
                continue
        if native is None:
            summary["unmatched_manifest"] += 1
            continue
        summary[f"matched_{match_type}"] += 1
        matched_native_urls.add(match_key_url(native.document_url))

        # Already migrated? (idempotent — once a row's date came from the bank
        # site we don't touch it again, whatever its precision: a Fed paper can
        # legitimately settle at month precision.)
        if row.get("date_source") == "bank_site":
            summary["already_day"] += 1
            continue

        native_url = native.document_url
        reasons = date_guards(row, native, key_from_pdf(native_url), seq_median, guards)
        guard_counts.update(reasons)
        use_native = native.date is not None and not reasons
        new_date = native.date.isoformat() if use_native else row.get("date")
        changes.append({
            "doc_id": row.get("doc_id"),
            "doc_type": row.get("doc_type"),
            "old_date": row.get("date"),
            "old_source": row.get("date_source") or "",
            "old_precision": row.get("date_precision") or "",
            "new_date": new_date,
            "native_date": native.date.isoformat() if native.date else "",
            "date_guard": ";".join(reasons),
            # the precision the row will carry: the native source's own when its
            # date is applied (Fed papers without a confirmed day stay "month"),
            # else the row's
            "date_precision": (native.date_precision if use_native
                               else row.get("date_precision") or ""),
            # False when the native record has no date or a guard kept the
            # row's date: apply_change then leaves date / date_precision /
            # date_source untouched (alt URL + handle only)
            "date_from_native": use_native,
            "match_type": match_type,
            "old_url": row.get(URL_KEY),
            "native_url": native_url,
            "repec_handle": repec_handle_from_source_url(row.get("source_url") or ""),
            "alt_url_added": native_url if native_url != (row.get(URL_KEY) or "") else "",
        })

    summary["native_only"] = sum(1 for u in native_by_url if u not in matched_native_urls)
    summary["date_guard"] = dict(guard_counts)
    return summary, changes


def apply_change(row: dict, change: dict) -> None:
    """Apply one proposed migration `change` to a manifest `row`, in place.

    Metadata only: date + precision/source, repec_handle, and the native URL
    registered in alt_urls (so dedup recognises it). doc_id / sha256 / local_path
    / document_url are deliberately left untouched — the file on disk is the same.

    A change whose native record carried no date (``date_from_native`` False)
    touches NONE of date / year / date_precision / date_source: the row's own
    (e.g. RePEc) date is kept with its own labels, never relabelled as a
    bank-site day.
    """
    if change.get("date_from_native", True):
        row["date"] = change["new_date"]
        # keep the derived `year` field consistent with the (possibly year-shifted) date
        if change.get("new_date"):
            row["year"] = int(change["new_date"][:4])
        row["date_precision"] = change.get("date_precision") or "day"
        row["date_source"] = "bank_site"
    if change.get("repec_handle"):
        row["repec_handle"] = change["repec_handle"]
    alt = change.get("alt_url_added")
    if alt and alt != row.get(URL_KEY):
        alts = list(row.get("alt_urls") or [])
        if alt not in alts:
            alts.append(alt)
        row["alt_urls"] = alts


def run_wp_migrate(bank_codes: Optional[Iterable[str]] = None,
                   csv_path: Optional[str] = None,
                   write: bool = False,
                   config: Optional[Config] = None,
                   guards: Optional[MigrateGuards] = None) -> dict[str, dict]:
    """Migration report for the requested banks (default: all wired).

    Default (``write=False``) is a dry run: writes nothing to the manifest, prints
    a per-bank summary and a CSV of proposed rewrites under data/reports/.

    With ``write=True`` it additionally applies the matched changes and atomically
    rewrites the manifest (metadata only — see :func:`apply_change`). Safety rails:
    the row count must be unchanged and the set of doc_ids identical before/after,
    or it raises before swapping the file in. Idempotent: a second run finds the
    rows already at day/bank_site and changes nothing. Returns {bank: summary}.
    """
    cfg = config or Config()
    fetcher = Fetcher(cfg)
    storage = Storage(cfg, fetcher)
    codes = [c for c in (bank_codes or _NATIVE.keys()) if c in _NATIVE]

    # An excluded doc_id that names no row is a typo: in a --write run the
    # row meant to be protected would be migrated (and, once bank_site, never
    # revisited), so stop before any work. A dry run only warns.
    if guards is not None and guards.exclude_doc_ids:
        known = {r.get("doc_id") for r in storage.iter_manifest()}
        unknown = sorted(guards.exclude_doc_ids - known)
        if unknown:
            msg = (f"{len(unknown)} excluded doc_id(s) not in the manifest: "
                   f"{', '.join(unknown[:10])}")
            if write:
                raise ValueError(msg + " (fix the exclude file before --write)")
            print(f"WARNING: {msg}", file=sys.stderr)

    results: dict[str, dict] = {}
    all_changes: list[dict] = []
    for bank in codes:
        # Re-read the manifest per bank (cheap; keeps the join self-contained).
        summary, changes = build_report(bank, fetcher, storage.iter_manifest(), guards=guards)
        for c in changes:
            c["bank"] = bank
        all_changes.extend(changes)
        results[bank] = summary
        applied = sum(1 for c in changes if c.get("date_from_native"))
        print(f"{bank}: {summary} (proposed changes: {len(changes)}; "
              f"date applied {applied}, date kept {len(changes) - applied})")

    if all_changes:
        out = csv_path or str(cfg.reports_dir / "wp_migrate.csv")
        cfg.reports_dir.mkdir(parents=True, exist_ok=True)
        fields = ["bank", "doc_id", "doc_type", "old_date", "old_source", "old_precision",
                  "new_date", "native_date", "date_precision", "date_guard",
                  "match_type", "old_url", "native_url", "repec_handle", "alt_url_added"]
        with open(out, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields)
            w.writeheader()
            for c in all_changes:
                w.writerow({k: c.get(k, "") for k in fields})
        print(f"wrote {len(all_changes)} proposed change(s) -> {out}", file=sys.stderr)
    else:
        print("no proposed changes (nothing matched, or all already migrated)",
              file=sys.stderr)

    if write and all_changes:
        change_by_id = {c["doc_id"]: c for c in all_changes}
        updates: dict[str, dict] = {}
        for row in storage.iter_manifest():
            c = change_by_id.get(row.get("doc_id"))
            if c is not None:
                apply_change(row, c)
                updates[row["doc_id"]] = row
        # Safety rails: every change matched a row; every update landed.
        # Exceptions, not asserts: `python -O` removes asserts.
        if len(updates) != len(change_by_id):
            raise RuntimeError(
                f"matched {len(updates)} != {len(change_by_id)} changes (doc_id mismatch?)")
        n = storage.rewrite_manifest(updates)
        if n < len(updates):
            raise RuntimeError(
                f"replaced {n} < {len(updates)} updates (>= because a bank file "
                f"with historical duplicate doc_id lines replaces/counts every "
                f"matching line)")
        print(f"MIGRATED {n} row(s) in place "
              f"(doc_id/sha256/local_path untouched)", file=sys.stderr)
    return results
