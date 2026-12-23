"""Orchestration: discover -> (download) -> manifest, then completeness."""
from __future__ import annotations

import csv
import json
import sys
from datetime import date, timedelta
from typing import Iterable, Iterator, Optional

from .adapters.base import get_adapter
from .banks import BIS_63
from .bis_bridge import (STATUSES as BRIDGE_STATUSES, HeldIndex, bridge, held_rows,
                         legacy_rows, norm_description)
from .config import Config
from .http import Fetcher, http_status
from .models import DocRecord, compute_doc_id
from .runreport import RunReport
from .sources.bis_speeches import BISSpeechIndex, parse_detail, parse_detail_meta
from .sources.recovery import Source
from .storage import Storage, normalize_url, status_key
from .taxonomy import DocType, FULL_SCOPE


def _make_storage(config: Optional[Config] = None,
                  html_to_pdf: Optional[bool] = None) -> tuple[Config, Fetcher, Storage]:
    """Build the (cfg, fetcher, storage) triplet every entry point needs.

    `html_to_pdf` overrides the config flag (e.g. False to keep HTML-only without
    spawning Chrome). Centralises what used to be ~9 copy-pasted blocks.
    """
    cfg = config or Config()
    if html_to_pdf is not None:
        cfg.html_to_pdf = html_to_pdf
    fetcher = Fetcher(cfg)
    return cfg, fetcher, Storage(cfg, fetcher)


def run_source(source: Source, *, dry_run: bool = False,
               config: Optional[Config] = None) -> dict[str, int]:
    """Drive a `Source`: make storage, enumerate its items, save them.

    The single uniform recovery entry point — a new official source only needs to
    implement `Source.items`, not re-derive the Storage/dedup/save plumbing.
    """
    cfg, fetcher, storage = _make_storage(config, source.html_to_pdf)
    return storage.save_many(source.items(fetcher, storage),
                             dry_run=dry_run, label=source.label)


def _record_discovery_errors(cfg: Config, errors: list[dict]) -> None:
    """Append discovery failures to data/discovery_errors.jsonl (audit trail)."""
    if not errors:
        return
    path = cfg.data_dir / "discovery_errors.jsonl"
    with path.open("a") as fh:
        for e in errors:
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")


def _discover_and_save_bank(code: str, fetcher: Fetcher, storage: Storage,
                            scope: tuple[DocType, ...], since: Optional[date],
                            dry_run: bool, native_only: bool,
                            report: Optional[RunReport]) -> tuple[dict[str, int], list[dict]]:
    """One bank's discover_all -> save_many, optionally folding the outcome
    into `report`'s per-source stats. Raises on adapter/storage failure —
    callers decide whether that's fatal (report is None) or per-bank
    recoverable (report is not None, caller wraps in try/except)."""
    adapter = get_adapter(code, fetcher)
    # Let native discovery skip documents already known by URL (incl.
    # alt_urls registered by migrations/data fixes, e.g. WP v3's native-URL
    # registration or the ECB D3 double-slash legacy rows) so a native-first
    # bank doesn't re-download/re-fetch its back-catalogue. Every native
    # branch reads this hook (see adapters/base.py `discover()`); C1 (shared
    # BIS index) and non-native RePEc D1/D2 are unaffected.
    adapter._skip_known_url = storage.is_known_url
    # C1 through the BIS walker (manual `discover` without --native-only):
    # bridged and twin pages are known by their page URL, and a page of a
    # legacy speech the bridge never saw is recognised by its metadata, so
    # this path never re-mints a moved speech (review of chantier R13).
    adapter._skip_known_source_url = storage.is_known_source_url
    if DocType.C1 in scope and not native_only:
        adapter._bis_twin_of = _held_speech_hook(storage, storage.cfg, fetcher, None, [code])
    recs = adapter.discover_all(scope=scope, since=since, native_only=native_only)
    counts = storage.save_many(recs, dry_run=dry_run, label=code)
    if report is not None:
        s = report.source(code)
        s.record_saved_counts(counts)
        # A blocked walk first, so it is never pushed out of the 5 samples.
        # It is a plain fetch error here; run() turns the LAST round's
        # blocked walks into a truncation (a later round may recover).
        for e in sorted(adapter.errors,
                        key=lambda e: not (isinstance(e, dict) and e.get("blocked"))):
            if isinstance(e, dict):
                s.record_fetch_error(f"{e.get('context', '?')}: {e.get('error', str(e))}")
            else:
                s.record_fetch_error(str(e))
    return counts, adapter.errors


def run(bank_codes: Optional[Iterable[str]] = None,
        scope: tuple[DocType, ...] = FULL_SCOPE,
        since: Optional[date] = None,
        dry_run: bool = True,
        config: Optional[Config] = None,
        max_rounds: int = 1,
        native_only: bool = False,
        report: Optional[RunReport] = None) -> dict[str, dict[str, int]]:
    """Crawl + (optionally) download. dry_run=True only indexes URLs.

    With ``max_rounds > 1`` the crawl repeats until a round downloads nothing
    new AND reports no errors (download + discovery) AND no bank crashed, or
    the cap is reached. Because saving is idempotent (dedup on doc_id +
    sha256), re-running only fills gaps left by transient failures — this is
    what makes a full rebuild converge to completeness instead of silently
    stopping one blip short.

    Note: when ``report`` is given, its per-source stats ACCUMULATE across
    every round (a history of everything seen this run), not just the final
    round's outcome — a bank that crashed in round 1 and succeeded in round 2
    still shows round 1's crash in the report, by design (it happened).

    Returns {bank_code: {status: count}} for the last round. Any unresolved
    discovery failures are written to ``data/discovery_errors.jsonl``.
    """
    cfg, fetcher, storage = _make_storage(config)
    codes = list(bank_codes) if bank_codes else [b.code for b in BIS_63]
    results: dict[str, dict[str, int]] = {}
    rounds = 1 if dry_run else max(1, max_rounds)

    round_no = 0
    last_disc_errors: list[dict] = []
    round_counts: dict[str, dict[str, int]] = {}
    for round_no in range(1, rounds + 1):
        round_saved = round_errors = round_crashes = 0
        last_disc_errors = []
        round_counts = {}
        for code in codes:
            if report is not None:
                try:
                    counts, errs = _discover_and_save_bank(
                        code, fetcher, storage, scope, since, dry_run,
                        native_only, report)
                except Exception as exc:  # noqa: BLE001 — per-bank recoverable
                    report.source(code).record_fetch_error(
                        f"adapter crashed: {exc}", truncated=True)
                    round_crashes += 1
                    continue
            else:
                # report is None: a crash here is NOT caught -- it propagates
                # out of run() entirely, so there is no round to keep clean
                # or retry; only the report-gated branch above needs the
                # crash counter.
                counts, errs = _discover_and_save_bank(
                    code, fetcher, storage, scope, since, dry_run,
                    native_only, report)
            results[code] = round_counts[code] = counts
            round_saved += counts.get("saved", 0)
            round_errors += counts.get("error", 0)
            last_disc_errors.extend(errs)
        _record_discovery_errors(cfg, last_disc_errors)
        if rounds > 1:
            print(f"[round {round_no}/{rounds}] saved={round_saved} "
                  f"errors={round_errors} discovery_failures={len(last_disc_errors)} "
                  f"crashes={round_crashes}",
                  file=sys.stderr, flush=True)
        if dry_run:
            break
        if (round_saved == 0 and round_errors == 0 and round_crashes == 0
                and not last_disc_errors):
            break

    if report is not None:
        # TASK-72, judged on the LAST round (a failure a later round
        # recovered must not degrade the run): a walk whose every listing
        # request failed is a truncation (rc 3 whatever other banks found),
        # and a bank's failed-download share above the threshold degrades.
        for e in last_disc_errors:
            if isinstance(e, dict) and e.get("blocked") and e.get("bank"):
                report.source(e["bank"]).truncated = True
        for code, counts in round_counts.items():
            judge_failure_share(code, counts, cfg, report)
    if last_disc_errors or (not dry_run and round_errors):
        print(f"!! INCOMPLETE after {round_no} round(s): "
              f"{len(last_disc_errors)} discovery failure(s) remain — see "
              f"{cfg.data_dir / 'discovery_errors.jsonl'}. Re-run to fill.",
              file=sys.stderr, flush=True)
    return results


def _held_speech_hook(storage: Storage, cfg: Config, fetcher, min_date: Optional[date],
                      banks: Optional[Iterable[str]] = None,
                      stamps: Optional[dict[str, list[tuple[str, Optional[str]]]]] = None,
                      resolved: Iterable[tuple[str, str]] = ()):
    """`twin_of(bank, detail_url, day, speaker, title, description, pdf_url)` for
    BISSpeechIndex: (owner doc_id, "twin_page" | "legacy_match") when the
    corpus already holds that speech, else None. Kinds (bis_bridge.HeldIndex.owner):
    "twin_page", "legacy_match", "held_match", "held_unreadable".

    - bis_bridge.HeldIndex: a held row with the same bank, speaker and
      title and, for a row holding a Drupal page, the same description;
    - within the walk: a second page of the same bank with the same
      description (two Drupal nodes of one speech) is a twin of the first.
    A "twin_page" hit is remembered in `stamps` (owner doc_id -> [(page
    URL, PDF URL or None)]) when given; a "legacy_match" never is (no description to check).
    """
    cache: dict[str, tuple[str, Optional[str]]] = {}

    def describe(url: str) -> tuple[str, Optional[str]]:
        if url not in cache:
            try:
                meta = parse_detail_meta(fetcher.get_text(url), url)
                cache[url] = ("ok", norm_description(meta.description))
            except Exception as exc:  # noqa: BLE001 - classified below
                cache[url] = ("dead" if http_status(exc) in (404, 410)
                              else "transient", None)
        return cache[url]

    idx = HeldIndex(cfg, describe)
    idx.add_rows(held_rows(storage, min_date=min_date,
                           banks=set(banks) if banks else None))
    for doc_id, detail in resolved:      # this run's bridge (dry run: not stamped)
        idx.add_page(doc_id, detail)
    # (bank, description) -> (page, doc_id) of the first page walked
    first_by_desc: dict[tuple[str, str], tuple[str, str]] = {}

    def twin_of(bank: str, detail_url: str, day, speaker: str, title: str,
                description: str, pdf_url: Optional[str] = None):
        hit = idx.owner(bank, day, speaker, title, description)
        if hit is None:
            key = (bank, norm_description(description))
            if not key[1]:
                return None
            first, first_id = first_by_desc.setdefault(
                key, (detail_url, compute_doc_id(bank, DocType.C1, pdf_url or detail_url)))
            if first == detail_url:
                return None
            hit = (first_id, "twin_page")
        if hit[1] == "twin_page" and stamps is not None:
            stamps.setdefault(hit[0], []).append((detail_url, pdf_url))
        return hit
    return twin_of


def mass_failure(counts: dict[str, int], cfg: Config,
                 detail_failures: int = 0, examined: int = 0, *,
                 frac: Optional[float] = None,
                 floor: Optional[int] = None) -> Optional[str]:
    """Why a `bis-sitemap` walk + save batch must not read as a clean run,
    or None.

    RunReport.finish ends `ok` as soon as one document is new, whatever
    failed: 168 of 249 speeches failed at rc 0 on 2026-12-10. Two rates,
    each judged alone (at least Config.bis_min_failed failures that are
    MORE than Config.bis_max_failed_fraction):
    - downloads: failed downloads (`error`, content refusals included) over
      downloads tried (saved + error) -- never diluted by the pages the walk
      re-reads every night without saving them (~91 BIS-own speeches);
    - pages: speech pages that could not be fetched or decided over pages
      examined.

    Failed retries of already-quarantined URLs are not counted.
    `frac` / `floor` default to the BIS settings (bis_max_failed_fraction,
    bis_min_failed); judge_failure_share passes the per-source ones."""
    # Failed retries of URLs already in the quarantine (the Sunday sweep's
    # QUARANTINE_RETRY=1, save_many's "error-quarantined" sub-count) are
    # known-dead, not tonight's failures: out of the share, numerator and
    # denominator (Marc, 2026-12-22).
    downloads = max(0, counts.get("error", 0) - counts.get("error-quarantined", 0))
    saved = counts.get("saved", 0)
    examined = max(examined, detail_failures)
    frac = cfg.bis_max_failed_fraction if frac is None else frac
    floor = cfg.bis_min_failed if floor is None else floor
    why = []
    if downloads >= floor and downloads > frac * (downloads + saved):
        why.append(f"{downloads} of {downloads + saved} downloads failed")
    if detail_failures >= floor and detail_failures > frac * examined:
        why.append(f"{detail_failures} of {examined} speech pages failed")
    if not why:
        return None
    return (f"{'; '.join(why)} (> {frac:.0%}; see download_errors.jsonl and "
            f"the run's error samples)")


def judge_failure_share(code: str, counts: dict[str, int], cfg: Config,
                        report: Optional[RunReport]) -> Optional[str]:
    """The BIS failure-share rule for any source (TASK-72): when `code`'s
    failed downloads number at least Config.source_min_failed and exceed
    Config.source_max_failed_fraction of its downloads tried, the run is
    degraded (rc 3) even if documents were new. Failed retries of URLs
    already quarantined ("error-quarantined") are not counted. Returns the
    reason, or None."""
    why = mass_failure(counts, cfg, frac=cfg.source_max_failed_fraction,
                       floor=cfg.source_min_failed)
    if why:
        print(f"{code}: {why}", file=sys.stderr, flush=True)
        if report is not None:
            report.degrade(f"{code}: {why}")
    return why


def run_bis_sitemap(since: Optional[date] = None,
                    until: Optional[date] = None,
                    only_banks: Optional[set[str]] = None,
                    dry_run: bool = True,
                    config: Optional[Config] = None,
                    max_per_year: Optional[int] = None,
                    report: Optional[RunReport] = None,
                    today: Optional[date] = None) -> dict[str, int]:
    """Discover C1 speeches from the BIS Drupal sitemap and (optionally) download.

    Single-pass across all 63 banks at once. Before the walk, legacy rows
    near the Drupal floor are bridged to their new URLs (bis_bridge: one
    request each, once; stamped unless dry_run) so a speech BIS moved and
    re-dated is never saved under a second doc_id. A bridge request that
    failed (5xx, network, 403/408/429, any unexpected answer) is a
    truncation, and every speech dated before
    the newest legacy date examined + Config.bis_bridge_margin_days is then
    left for the next run. Returns a global {status: count} dict.
    """
    cfg, fetcher, storage = _make_storage(config)
    bis = BISSpeechIndex(fetcher)
    stats = report.source("bis-sitemap") if report is not None else None

    margin = timedelta(days=cfg.bis_bridge_margin_days)
    start = max(since, cfg.bis_drupal_floor) if since else cfg.bis_drupal_floor
    rows = legacy_rows(storage, min_date=start - margin, banks=only_banks)
    res = bridge(storage, fetcher, rows, write=not dry_run)
    print(f"bis-sitemap: legacy bridge {res.counts} (dry_run={dry_run})",
          file=sys.stderr, flush=True)
    skip_before = None
    for u in res.unresolved:
        if u["status"] == "error":
            if stats is not None:
                stats.record_fetch_error(
                    f"bridge {u['source_url']}: {u['detail']}", truncated=True)
        elif u["status"] == "unreadable":
            # BIS redirected into /speeches/ with a URL shape we do not read:
            # listed loudly, but permanent, so it does not hold the walk back
            if stats is not None:
                stats.record_fetch_error(
                    f"bridge {u['source_url']}: unreadable redirect {u['detail']}")
        elif stats is not None:
            stats.record_skip("bridge_unresolved", f"{u['status']} {u['source_url']}")
    if res.counts["errors"] and res.max_legacy_date is not None:
        skip_before = res.max_legacy_date + margin

    def skip_url(u: str) -> bool:
        return storage.is_known_url(u) or normalize_url(u) in res.pdf_urls

    def skip_source_url(u: str) -> bool:
        return storage.is_known_source_url(u) or normalize_url(u) in res.detail_urls

    # A Drupal page the URL indexes do not know may still be a speech the
    # corpus holds: a twin node, or the page of a legacy row whose redirect
    # is gone or wrong (_held_speech_hook). Twins are stamped (page + PDF)
    # on their owner when writing; legacy matches are only listed.
    twin_stamps: dict[str, list[tuple[str, Optional[str]]]] = {}
    span = max(cfg.bis_bridge_margin_days, cfg.bis_twin_days, cfg.bis_unbridged_match_days)
    twin_of = _held_speech_hook(storage, cfg, fetcher, start - timedelta(days=span),
                                only_banks, twin_stamps, res.resolved_rows)

    recs: Iterator[DocRecord] = bis.discover(
        since=since, until=until, only_banks=only_banks,
        max_per_year=max_per_year,
        skip_url=skip_url, skip_source_url=skip_source_url,
        skip_before=skip_before, stats=stats, today=today, twin_of=twin_of,
    )
    counts = storage.save_many(recs, dry_run=dry_run, label="bis-sitemap")
    if twin_stamps and not dry_run:
        storage.stamp_alt_urls(
            {d: [pdf for _, pdf in hits if pdf] for d, hits in twin_stamps.items()},
            {d: [page for page, _ in hits] for d, hits in twin_stamps.items()})
    if stats is not None: stats.record_saved_counts(counts)
    failure = mass_failure(counts, cfg, bis.detail_failures, bis.pages_examined)
    if failure:
        print(f"bis-sitemap: {failure}", file=sys.stderr, flush=True)
        if report is not None:
            report.degrade(f"bis-sitemap: {failure}")
    if storage.bis_text_missing:
        # TASK-74.1: one speech page without its text already means the BIS
        # template may have changed; a few such pages a night would never
        # reach the mass_failure floor.
        why = (f"bis-sitemap: {storage.bis_text_missing} speech page(s) without speech text "
               f"under {cfg.bis_speech_text_selector!r} (template change?)")
        print(why, file=sys.stderr, flush=True)
        if report is not None:
            report.degrade(why)
    return counts


def run_bis_bridge(write: bool = False,
                   years: Optional[tuple[int, int]] = None,
                   banks: Optional[set[str]] = None,
                   config: Optional[Config] = None,
                   report: Optional[RunReport] = None) -> dict[str, int]:
    """Bridge EVERY legacy C1 row to its Drupal URLs (`bis-bridge`, R13).

    One-shot maintenance run (~17.8k requests once): dry-run unless
    `write`; resumable (bridged rows are skipped, stamps flushed every
    Config.bis_bridge_flush_every rows). Rows not resolved are listed in
    reports/bis_bridge_unresolved.csv (rewritten each run). A failed
    request (5xx, network) is a fetch error: the run ends degraded (rc 3)
    and a re-run finishes the job."""
    cfg, fetcher, storage = _make_storage(config)
    stats = report.source("bis-bridge") if report is not None else None
    rows = legacy_rows(storage, banks=banks, years=years)
    res = bridge(storage, fetcher, rows, write=write, progress_every=1000)
    out = cfg.reports_dir / "bis_bridge_unresolved.csv"
    with open(out, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["doc_id", "bank", "date", "title",
                                           "source_url", "status", "detail"])
        w.writeheader()
        w.writerows(res.unresolved)
    for u in res.unresolved:
        if stats is None:
            continue
        if u["status"] == "error":
            stats.record_fetch_error(f"bridge {u['source_url']}: {u['detail']}")
        else:
            stats.record_skip(u["status"], u["source_url"])
    if stats is not None:
        stats.docs_seen += sum(res.counts.values())
    print(f"bis-bridge: {res.counts} write={write} unresolved -> {out}",
          file=sys.stderr, flush=True)
    return {k: res.counts[k] for k in BRIDGE_STATUSES}


def _disk_missing_index(storage: Storage, raw,
                        *, only_banks: Optional[set[str]] = None,
                        doc_types: Optional[set[str]] = None,
                        min_year: Optional[int] = None,
                        max_year: Optional[int] = None) -> dict[str, "object"]:
    """Map ``doc_id -> Path`` for on-disk PDFs not yet in the manifest.

    The on-disk filename stem *is* the cb_corpus ``doc_id``, so this is exactly
    the set of documents whose bytes are present but whose manifest row is gone.
    """
    missing: dict[str, object] = {}
    for bank_dir in sorted(p for p in raw.iterdir() if p.is_dir()):
        if only_banks and bank_dir.name not in only_banks:
            continue
        for dt_dir in sorted(p for p in bank_dir.iterdir() if p.is_dir()):
            if doc_types and dt_dir.name.upper() not in doc_types:
                continue
            for year_dir in dt_dir.iterdir():
                if not year_dir.is_dir() or not year_dir.name.isdigit():
                    continue
                year = int(year_dir.name)
                if (min_year and year < min_year) or (max_year and year > max_year):
                    continue
                for f in year_dir.glob("*.pdf"):
                    if f.stem not in storage._ids:
                        missing[f.stem] = f
    return missing


def _apply_reindex(recs: Iterable[DocRecord], storage: Storage,
                   missing: dict, *, dry_run: bool) -> dict[str, int]:
    """Reindex each discovered record whose ``doc_id`` is an on-disk missing file.

    Mutates ``missing`` (pops matched ids) so the caller can report what stayed
    unmatched. Records not on disk are ignored (we only index files we have).
    Statuses are tallied by `storage.status_key`: an on-disk PDF that fails
    the content check (`skip:bad-content`, issue #21) gets its own
    "bad-content" key instead of vanishing into "skip".
    """
    counts: dict[str, int] = {"matched": 0, "reindexed": 0, "skip": 0}
    for rec in recs:
        path = missing.get(rec.doc_id)
        if path is None:
            continue
        counts["matched"] += 1
        status = status_key(storage.reindex(rec, path, dry_run=dry_run))
        counts[status] = counts.get(status, 0) + 1
        missing.pop(rec.doc_id, None)
    return counts


def reindex_native_from_disk(bank_codes: Optional[Iterable[str]] = None,
                             scope: tuple[DocType, ...] = FULL_SCOPE,
                             since: Optional[date] = None,
                             dry_run: bool = True,
                             config: Optional[Config] = None,
                             min_year: Optional[int] = None,
                             max_year: Optional[int] = None) -> dict[str, int]:
    """Rebuild manifest rows for on-disk *native-adapter* docs missing from it.

    Re-runs each bank's adapter discovery (listing pages only — **no PDF
    downloads**) and matches every discovered :class:`DocRecord` to an on-disk
    file by ``doc_id``. Recovers the exact publication date AND the real title
    for documents scraped from bank sites (C1 speeches, A1/A2/A3 decisions &
    minutes, E reports, …) — i.e. everything that did NOT come from BIS sitemaps
    or RePEc. Matching requires the bank site to still expose the same URLs the
    files were scraped from; anything that no longer resolves stays unmatched
    (reported, never silently dropped). ``dry_run`` writes nothing.
    """
    cfg, fetcher, storage = _make_storage(config, html_to_pdf=False)
    doc_types = {dt.code for dt in scope}
    missing = _disk_missing_index(
        storage, cfg.raw_dir,
        only_banks=set(bank_codes) if bank_codes else None,
        doc_types=doc_types, min_year=min_year, max_year=max_year,
    )
    n0 = len(missing)
    counts = {"missing_on_disk": n0, "matched": 0, "reindexed": 0,
              "skip": 0, "unmatched": 0, "failed_banks": 0, "discovery_errors": 0}
    if not n0:
        print("reindex(native): no unindexed docs on disk for this scope",
              file=sys.stderr, flush=True)
        return counts

    codes = list(bank_codes) if bank_codes else [b.code for b in BIS_63]
    print(f"reindex(native): {n0} unindexed docs on disk; re-running discovery "
          f"for {len(codes)} bank(s) (listing pages only, no PDF downloads)…",
          file=sys.stderr, flush=True)
    disc_errors: list[dict] = []
    try:
        for code in codes:
            try:
                adapter = get_adapter(code, fetcher)
                c = _apply_reindex(adapter.discover_all(scope=scope, since=since),
                                   storage, missing, dry_run=dry_run)
            except Exception as exc:  # noqa: BLE001 — one bad bank never aborts the run
                print(f"  {code}: discovery failed: {type(exc).__name__}: {exc}",
                      file=sys.stderr, flush=True)
                counts["failed_banks"] += 1       # counted: the command exits 3
                continue
            for k, v in c.items():
                counts[k] = counts.get(k, 0) + v
            errs = getattr(adapter, "errors", [])
            counts["discovery_errors"] += len(errs)
            disc_errors.extend(errs)
    finally:
        # Duplicate-content files: remember their URL on the owning row (B1).
        storage.flush_duplicate_stamps("reindex(native)", dry_run=dry_run, safe=True)
    _record_discovery_errors(cfg, disc_errors)
    counts["unmatched"] = len(missing)
    print(f"reindex(native): matched={counts['matched']} "
          f"reindexed={counts.get('reindexed', 0)} "
          f"bad_content={counts.get('bad-content', 0)} dry_run={dry_run} "
          f"unmatched={len(missing)} (unmatched = URL no longer exposed by the "
          f"bank site, or non-native source)", file=sys.stderr, flush=True)
    return counts


class BISSitemapIndexEmpty(RuntimeError):
    """`reindex_bis_from_disk` found no yearly BIS sitemap to match against
    (index unreachable, or the post-2026-08 Drupal index with no
    sitemap_documents_YYYY.xml). The CLI turns it into `error: ...`, exit 1."""


def reindex_bis_from_disk(only_banks: Optional[set[str]] = None,
                          dry_run: bool = True,
                          config: Optional[Config] = None,
                          fetch_titles: bool = False,
                          min_year: Optional[int] = None,
                          max_year: Optional[int] = None) -> dict[str, int]:
    """Rebuild manifest rows for C1 speeches whose PDF is on disk but unindexed.

    Use when the manifest was reset/lost while downloaded PDFs accumulated: the
    files are present but their rich metadata (exact publication date, URL) is
    gone. This recovers it **without re-downloading anything** — it fetches only
    the BIS yearly sitemaps (a few dozen XML files), and matches each sitemap URL
    to an on-disk file by recomputing the stable ``doc_id = sha1(bank|C1|url)``
    (the on-disk folder already tells us the bank). The exact date comes from the
    URL slug (``r<YYMMDD>``).

    ``fetch_titles`` additionally fetches each *matched* speech's detail page for
    a human title (one HTTP request per matched file — slower; off by default).
    ``dry_run`` reports matches without writing to the manifest.
    """
    cfg, fetcher, storage = _make_storage(config, html_to_pdf=False)
    raw = cfg.raw_dir

    # 1. On-disk C1 PDFs whose doc_id is not in the manifest, bucketed by year.
    missing_by_year: dict[int, dict[str, tuple[str, "object"]]] = {}
    banks_by_year: dict[int, set[str]] = {}
    n_missing = 0
    for bank_dir in sorted(p for p in raw.iterdir() if p.is_dir()):
        bank = bank_dir.name
        if only_banks and bank not in only_banks:
            continue
        c1_dir = bank_dir / "C1"
        if not c1_dir.is_dir():
            continue
        for year_dir in c1_dir.iterdir():
            if not year_dir.is_dir() or not year_dir.name.isdigit():
                continue
            year = int(year_dir.name)
            if (min_year and year < min_year) or (max_year and year > max_year):
                continue
            for f in year_dir.glob("*.pdf"):
                doc_id = f.stem
                if doc_id in storage._ids:
                    continue
                missing_by_year.setdefault(year, {})[doc_id] = (bank, f)
                banks_by_year.setdefault(year, set()).add(bank)
                n_missing += 1

    counts = {"missing_on_disk": n_missing, "matched": 0, "reindexed": 0,
              "skip": 0, "unmatched": 0}
    if not n_missing:
        print("reindex: no unindexed C1 PDFs on disk — nothing to do",
              file=sys.stderr, flush=True)
        return counts

    print(f"reindex: {n_missing} unindexed C1 PDFs across {len(missing_by_year)} "
          f"year(s); fetching BIS sitemaps (no PDF downloads)…",
          file=sys.stderr, flush=True)

    # 2. Walk the BIS yearly sitemaps for exactly those years; match by hash.
    bis = BISSpeechIndex(fetcher)
    try:
        sitemaps = {y: u for y, u in bis.list_years()}
    except Exception as exc:  # noqa: BLE001
        raise BISSitemapIndexEmpty(
            f"reindex: could not fetch the BIS sitemap index: {exc}; nothing "
            f"can be matched ({n_missing} unindexed C1 PDFs left as is)") from exc
    if not sitemaps:
        # Since BIS moved to the Drupal sitemap (2026-08) the index lists no
        # yearly sitemap_documents_YYYY.xml (those now 404): every file would
        # come out "unmatched" and the run would look clean. Fail instead.
        raise BISSitemapIndexEmpty(
            "reindex: the BIS sitemap index lists no yearly "
            "sitemap_documents_YYYY.xml (BIS moved to the Drupal sitemap; the "
            "yearly sitemaps are gone), so --source bis-sitemap cannot match "
            f"anything ({n_missing} unindexed C1 PDFs left as is)")

    try:
        for year in sorted(missing_by_year):
            bucket = missing_by_year[year]
            banks = banks_by_year[year]
            url = sitemaps.get(year)
            if url is None:
                continue  # year not covered by BIS sitemaps (e.g. pre-1996)
            try:
                metas = bis.speeches_for_year(year, url)
            except Exception as exc:  # noqa: BLE001 — one bad year never aborts the run
                print(f"  {year}: yearly sitemap failed: {type(exc).__name__}: {exc}",
                      file=sys.stderr, flush=True)
                counts["failed_years"] = counts.get("failed_years", 0) + 1   # exit 3
                continue
            for meta in metas:
                if not bucket:
                    break
                for bank in banks:
                    cand = compute_doc_id(bank, DocType.C1, meta.document_url)
                    hit = bucket.get(cand)
                    if hit is None or hit[0] != bank:
                        continue
                    counts["matched"] += 1
                    title = ""
                    if fetch_titles:
                        try:
                            title, _ = parse_detail(fetcher.get_text(meta.detail_url))
                        except Exception:  # noqa: BLE001
                            title = ""
                    rec = DocRecord(
                        bank_code=bank, doc_type=DocType.C1,
                        title=title or meta.document_url, document_url=meta.document_url,
                        source_url=meta.detail_url, date=meta.date,
                        provenance="bis_index", mime_type="application/pdf",
                        # r<YYMMDD> in the BIS review slug
                        date_precision="day" if meta.date else None,
                    )
                    status = status_key(storage.reindex(rec, hit[1], dry_run=dry_run))
                    counts[status] = counts.get(status, 0) + 1
                    del bucket[cand]
                    break
    finally:
        # Duplicate-content files: remember their URL on the owning row (B1).
        storage.flush_duplicate_stamps("reindex(bis)", dry_run=dry_run, safe=True)

    counts["unmatched"] = sum(len(b) for b in missing_by_year.values())
    print(f"reindex: matched={counts['matched']} "
          f"reindexed={counts.get('reindexed', 0)} "
          f"bad_content={counts.get('bad-content', 0)} dry_run={dry_run} "
          f"unmatched={counts['unmatched']} (unmatched = on disk but not found in "
          f"BIS sitemaps — pre-1996 or non-BIS-sourced)",
          file=sys.stderr, flush=True)
    return counts


class _KnownUrlFilter:
    """Keeps a RePEc record out of `save()` when its `document_url` is the
    `document_url` of ANOTHER row (TASK-78).

    The RePEc walk skips a paper only when its IDEAS page is known. A paper a
    native adapter saved first comes back from RePEc under another spelling of
    the same PDF URL (the ECB's `https://www.ecb.europa.eu//pub/...`): a new
    doc_id (models.DocRecord.doc_id hashes the raw URL), a download, and, when
    the bytes differ, a second row (wp3250, op389, wp3299). Known here means:
    equal after normalize_url to a row's `document_url`, read once per run
    from the manifests. `alt_urls` do not count: they are no identity (one
    alternate can be shared by distinct papers, e.g. language versions or a
    revision), so a record matching only an alternate goes to save() and its
    content dedup decides, as before. A record whose own doc_id is indexed
    also goes to save() (`skip:already-indexed`, as before).

    A kept-out record is counted (`known_url` in the run report, one stderr
    line per bank) and, outside a dry run, its IDEAS page is stamped on the
    owner row's `alt_source_urls` (Storage.stamp_duplicates, as
    duplicate-content stamping does, with a line in
    `reports/duplicate_stamps.jsonl`), so the next night skips the paper at its
    page. The URL spelling itself is never added to `alt_urls`: it normalizes to
    the owner's own URL. An HTML-rendered owner is not stamped
    (is_stampable_owner); a failed stamp is a warning: either way the record is
    still kept out, never saved twice, and the walk goes on."""

    def __init__(self, storage: Storage):
        self.storage = storage
        self.owner: dict[str, str] = {}
        self.ids: set[str] = set()
        for row in storage.iter_manifest():
            did = row.get("doc_id")
            if not did:
                continue
            self.ids.add(did)
            u = row.get("document_url")
            if isinstance(u, str) and u:
                self.owner.setdefault(normalize_url(u), did)

    def __call__(self, recs: Iterable[DocRecord], code: str, *, dry_run: bool,
                 stats=None) -> Iterator[DocRecord]:
        kept_out = stamped = 0
        try:
            for r in recs:
                owner = self.owner.get(normalize_url(r.document_url or ""))
                if owner is None or owner == r.doc_id or r.doc_id in self.ids:
                    yield r
                    continue
                kept_out += 1
                if stats is not None:
                    stats.record_skip("known_url", r.document_url)
                if dry_run:
                    continue
                try:
                    _, _, persisted = self.storage.stamp_duplicates(
                        [{"url": r.document_url, "source_url": r.source_url or "",
                          "owner_doc_id": owner}], f"repec:{code}")
                    stamped += owner in persisted
                except Exception as exc:  # noqa: BLE001 - bookkeeping must not stop the walk
                    print(f"[repec:{code}] WARNING: known-url stamp on {owner} failed: "
                          f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        finally:
            if kept_out:
                print(f"[repec:{code}] known-url: {kept_out} (PDF URL already another row's; "
                      f"not saved" + ("" if dry_run else f", {stamped} stamped on the owner")
                      + ")", file=sys.stderr, flush=True)


def run_repec(bank_codes: Optional[Iterable[str]] = None,
              dry_run: bool = True,
              config: Optional[Config] = None,
              incremental: bool = False,
              report: Optional[RunReport] = None) -> dict[str, dict[str, int]]:
    """Discover + (optionally) download RePEc working papers (D1/D2) for every
    SERIES-wired bank, following IDEAS pagination so the full back-catalogue is
    captured (not just the ~200 newest per series).

    One pass per bank, idempotent (dedup on doc_id + sha256), so re-running only
    fills gaps. Papers already known by their IDEAS source URL are skipped
    BEFORE the per-paper fetch in BOTH modes (collision-free by construction:
    the tested URL IS the record's own source_url). With ``incremental=True``
    (nightly mode), a series' pagination additionally stops at the first
    listing page that is fully known (the weekly full sweep omits this to
    still catch backfills, keeping full pagination for completeness). Returns
    {bank_code: {status: count}}.
    """
    from .sources.repec import RePEcDiscovery, SERIES
    cfg, fetcher, storage = _make_storage(config)
    rep = RePEcDiscovery(fetcher)
    known = _KnownUrlFilter(storage)
    codes = list(bank_codes) if bank_codes else list(SERIES.keys())
    results: dict[str, dict[str, int]] = {}
    for code in codes:
        if code not in SERIES:
            continue
        if report is not None:
            try:
                counts = storage.save_many(known(
                    rep.discover_bank(
                        code,
                        # Always skip by source_url: in RePEc the tested URL IS the
                        # record's own source_url (one paper page, one record), so
                        # this pre-fetch skip is collision-free by construction, in
                        # both modes. stop_on_known stays incremental-only: full
                        # sweeps keep full pagination for completeness, they just
                        # stop re-fetching pages of papers already owned.
                        skip_url=storage.is_known_source_url,
                        stop_on_known=incremental,
                        # Threaded down to _series_paper_pages: a listing-page
                        # fetch failure is recorded as truncation, never a
                        # silent "last page reached" (see repec.py).
                        stats=report.source(code)),
                    code, dry_run=dry_run, stats=report.source(code)),
                    dry_run=dry_run, label=f"repec:{code}")
            except Exception as exc:  # noqa: BLE001 — per-bank recoverable
                report.source(code).record_fetch_error(
                    f"adapter crashed: {exc}", truncated=True)
                continue
            results[code] = counts
            report.source(code).record_saved_counts(counts)
            judge_failure_share(f"repec:{code}", counts, cfg, report)
        else:
            results[code] = storage.save_many(known(
                rep.discover_bank(
                    code,
                    skip_url=storage.is_known_source_url,
                    stop_on_known=incremental),
                code, dry_run=dry_run),
                dry_run=dry_run, label=f"repec:{code}")
    return results


def run_wayback_recovery(bank_code: str, url_prefix: str, doc_type: DocType,
                         title_fn=None, dry_run: bool = True,
                         config: Optional[Config] = None) -> dict[str, int]:
    """Recover official PDFs the bank took offline, from the Wayback Machine.

    Lists archived PDFs under `url_prefix` (CDX), and saves one record per paper
    with `document_url` = the original (dead) bank URL [for citation + stable doc_id]
    and the Wayback raw-snapshot URL as the fallback Storage actually downloads.
    Date is the year embedded in the URL; `provenance="wayback"`.
    """
    from .sources.wayback import WaybackSource
    return run_source(WaybackSource(bank_code, url_prefix, doc_type, title_fn),
                      dry_run=dry_run, config=config)


def run_repec_wayback_recovery(bank_code: str, dry_run: bool = False,
                               config: Optional[Config] = None,
                               report: Optional[RunReport] = None) -> dict[str, int]:
    """Recover RePEc working papers whose official PDF is dead, via the Wayback
    Machine, keying on each paper's EXACT url (for opaque-path sources like the
    Riksbank). Re-discovers the bank, skips papers already saved, and for the
    missing ones adds the archived snapshot as a fallback Storage downloads.
    Dates/titles come from IDEAS; provenance is set to "wayback".

    With `report` given, a `SourceStats` (keyed `repec-wb:<bank_code>`) is
    threaded down into the re-discovery walk so a listing-page fetch failure
    is recorded as truncation, exactly like `run_repec` — this re-discovery
    is IDEAS pagination too, so it must not go silent just because it has no
    `report` wired by default (`report=None` preserves that prior silence).
    """
    from .sources.repec import RePEcDiscovery
    from .sources.wayback import wayback_for_url
    cfg, fetcher, storage = _make_storage(config)
    rep = RePEcDiscovery(fetcher)
    stats = report.source(f"repec-wb:{bank_code}") if report is not None else None

    def _recs() -> Iterator[DocRecord]:
        for rec in rep.discover_bank(bank_code, stats=stats):
            # Skip by URL (not doc_id): already-saved papers — incl. ones recovered
            # earlier with a different date precision — share the same document_url, so
            # this avoids both re-pinging Wayback and creating date-mismatch dupes.
            if storage.is_known_url(rec.document_url) or rec.doc_id in storage._ids:
                continue
            wb = wayback_for_url(fetcher, rec.document_url)
            if wb:
                rec.alt_urls = list(rec.alt_urls) + [wb]
                rec.provenance = "wayback"
            yield rec

    return storage.save_many(_recs(), dry_run=dry_run, label=f"repec-wb:{bank_code}")


def run_boe_wp_recovery(years=None, dry_run: bool = True,
                        config: Optional[Config] = None) -> dict[str, int]:
    """Fetch Bank of England staff working papers (D1) from the BoE's own sitemap
    — the live official source, covering papers IDEAS only has dead URLs for.
    Skips papers already in the manifest (by URL)."""
    from .sources.boe_wp import sitemap_pages, paper_pdf
    cfg, fetcher, storage = _make_storage(config)

    def _recs() -> Iterator[DocRecord]:
        for d, page, derived in sitemap_pages(fetcher, years):
            if storage.is_known_url(derived):
                continue                       # already have it (= the IDEAS media URL)
            got = paper_pdf(fetcher, page)     # read the page for the REAL pdf link
            if got is None:
                continue
            title, pdf = got
            if storage.is_known_url(pdf):
                continue
            yield DocRecord(
                bank_code="gb", doc_type=DocType.D1, title=title,
                document_url=pdf, date=d, provenance="bank_site",
                mime_type="application/pdf",
                # sitemap_pages only knows the year (date(y, 1, 1)).
                date_precision="year", date_source="bank_site",
            )

    return storage.save_many(_recs(), dry_run=dry_run, label="boe-wp")


def run_boe_recovery(sitemap_path: str, doc_type: DocType, href_filter: str,
                     years=None, dry_run: bool = True,
                     config: Optional[Config] = None) -> dict[str, int]:
    """Generic Bank of England recovery from a sitemap section (the live official
    source). Works for any doc type — minutes (A3), MP report (E1), FSR (E2)…
    A page's linked PDF is taken when present, else the HTML page is the artifact
    (rendered to PDF by Storage). Skips docs already in the manifest (by URL).

    Date: the sitemap only knows the year. For a series with a date rule
    (dates.POLICY_DATE_RULES: minutes A3, Monetary Policy Report E1) the
    title, then the page / file URL, give the day or the month -- kept only
    when it falls in the URL's year, as the `policy-dates` backfill does.
    Otherwise 1 January of the year, precision `year`."""
    from .dates import STATUS_DATED, infer_policy_date
    from .sources.boe_wp import doc_pages, page_doc
    cfg, fetcher, storage = _make_storage(config)

    def _recs() -> Iterator[DocRecord]:
        for d, page in doc_pages(fetcher, sitemap_path, href_filter, years):
            got = page_doc(fetcher, page)
            if got is None:
                continue
            title, pdf = got
            url = pdf or page              # PDF if linked, else the HTML page
            if storage.is_known_url(url):
                continue
            # doc_pages only knows the year (date(y, 1, 1)).
            rec_date, prec = d, "year"
            inf = infer_policy_date("gb", doc_type, title=title, document_url=url, source_url=page)
            if inf.status == STATUS_DATED and inf.match.date.year == d.year:
                rec_date, prec = inf.match.date, inf.match.precision
            yield DocRecord(
                bank_code="gb", doc_type=doc_type, title=title,
                document_url=url, source_url=page, date=rec_date, provenance="bank_site",
                mime_type="application/pdf" if pdf else "",
                date_precision=prec, date_source="bank_site",
            )

    return storage.save_many(_recs(), dry_run=dry_run, label=f"boe:{doc_type.code}")


def run_listing_pdf_recovery(bank_code: str, doc_type: DocType, listing_urls,
                             path_regex: str, title: str, url_template=None,
                             mime: str = "application/pdf", dry_run: bool = True,
                             config: Optional[Config] = None) -> dict[str, int]:
    """Generic recovery: scrape listing page(s) and save matching PDFs.

    Two modes:
      - default: `path_regex` group 1 = full PDF path, group 2 = YYYYMMDD.
      - `url_template` set: `path_regex` group 1 = YYYYMMDD, and the PDF URL is
        `url_template.format(d=<date8>)` (for date-constructable archives the page
        only lists via JS / a landing page, e.g. press-conference transcripts).
    Matches the RAW HTML (not just <a href>); skips PDFs already in the manifest."""
    import re
    from datetime import date as _date
    from urllib.parse import urljoin
    rx = re.compile(path_regex, re.I)
    cfg, fetcher, storage = _make_storage(config)

    def _recs() -> Iterator[DocRecord]:
        seen: set[str] = set()
        for lu in listing_urls:
            try:
                html = fetcher.get_text(lu)
            except Exception:
                continue
            html = html.replace("\\/", "/")    # unescape JSON-embedded URLs (JS archives)
            for m in rx.finditer(html):
                ds = m.group(1) if url_template else m.group(2)
                try:
                    d = _date(int(ds[:4]), int(ds[4:6]), int(ds[6:8]))
                except (ValueError, IndexError):
                    continue
                url = urljoin(lu, url_template.format(d=ds) if url_template else m.group(1))
                if url in seen or storage.is_known_url(url):
                    continue
                seen.add(url)
                yield DocRecord(
                    bank_code=bank_code, doc_type=doc_type,
                    title=f"{title} {d.isoformat()}", document_url=url, date=d,
                    provenance="bank_site", mime_type=mime,
                    date_precision="day",    # `path_regex` captures a YYYYMMDD
                )

    return storage.save_many(_recs(), dry_run=dry_run, label=f"{bank_code}:{doc_type.code}")


def run_ecb_pub_recovery(section: str, doc_type: DocType, mime: str = "application/pdf",
                         since_year: int = 1997, cdx_fallback_prefix: Optional[str] = None,
                         date_fmt: str = "auto", name_filter: Optional[str] = None,
                         dry_run: bool = False,
                         config: Optional[Config] = None) -> dict[str, int]:
    """Recover an ECB publication section.

    PRIMARY: the bank's per-section/year static includes
    (`/press/<section>/date/<year>/html/index_include.en.html`) — canonical, no JS.
    FALLBACK (kept on purpose for resilience): Wayback CDX enumeration under
    `cdx_fallback_prefix`, used only when the section serves no includes.
    `mime=""` saves HTML as-is (no Chrome render), e.g. for interviews.
    """
    import re
    from .dates import STATUS_DATED, infer_policy_date
    from .sources.ecb_pub import section_include_docs, date_and_precision_from_url
    from .sources.wayback import cdx_pdfs, raw_url
    cfg, fetcher, storage = _make_storage(config, html_to_pdf=(False if not mime else None))
    cur = date.today().year
    exts = (".en.pdf",) if mime else (".en.html", ".en.pdf")

    def _date_of(url):
        """A series with a date rule (dates.POLICY_DATE_RULES, e.g. the staff
        projections: `projectionsYYYYMM`, a month) is read by that rule -- the
        same reading as the `policy-dates` backfill, and one a digit-only
        file hash cannot fool. Any other section: the filename format."""
        inf = infer_policy_date("ecb", doc_type, document_url=url)
        if inf.status == STATUS_DATED:
            return inf.match.date, inf.match.precision
        return date_and_precision_from_url(url, date_fmt)

    def _emit(url, d, prec, alt=None):
        # `prec` follows the filename format the date was read from
        # (YYYYMM -> month, bare YYYY -> year), never a blanket "day".
        return DocRecord(bank_code="ecb", doc_type=doc_type,
                         title=f"ECB {doc_type.name} {d.isoformat()}",
                         document_url=url, alt_urls=alt or [], date=d,
                         provenance="bank_site", mime_type=mime,
                         date_precision=prec, date_source="bank_site")

    def _recs() -> Iterator[DocRecord]:
        seen: set[str] = set()
        # Probe a recent year: does this section serve per-year includes at all?
        # (Avoids hammering ~30 missing-include URLs before falling back.)
        serves_includes = any(section_include_docs(fetcher, section, y, exts=exts) is not None
                              for y in (cur, cur - 1))
        if serves_includes:                                   # PRIMARY
            for year in range(since_year, cur + 1):
                for u in section_include_docs(fetcher, section, year, exts=exts) or []:
                    u = u.split("?")[0]
                    if u in seen or storage.is_known_url(u):
                        continue
                    seen.add(u)
                    d, prec = _date_of(u)
                    if d:
                        yield _emit(u, d, prec)
        elif cdx_fallback_prefix:                             # FALLBACK: legacy CDX method
            nf = re.compile(name_filter, re.I) if name_filter else None
            cdx_mime = "application/pdf" if mime else "text/html"
            en_ext = "en.pdf" if mime else "en.html"
            for o, t in cdx_pdfs(fetcher, cdx_fallback_prefix, mimetype=cdx_mime):
                o = o.split("?")[0]
                fn = o.rsplit("/", 1)[-1]
                if not fn.lower().endswith(en_ext):            # English-language docs only
                    continue
                if nf and not nf.search(fn):
                    continue
                if o in seen or storage.is_known_url(o):
                    continue
                seen.add(o)
                d, prec = _date_of(o)
                if d:
                    yield _emit(o, d, prec, alt=[raw_url(o, t)])

    return storage.save_many(_recs(), dry_run=dry_run, label=f"ecb:{doc_type.code}")
