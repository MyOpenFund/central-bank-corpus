"""Bridge legacy BIS speech rows to the 2026 Drupal URLs (chantier R13).

Until mid-2026 every C1 speech came from `https://www.bis.org/review/
rYYMMDDx.pdf` (detail page `.htm`); `doc_id = sha1(bank|C1|url)` binds the
row to that URL forever. BIS then moved every speech to `/speeches/
YYYYMMDD-<slug>` (PDF: `<page>.pdf`), often re-dated (+0 to 29 days), and
now answers the old `.htm` AND `.pdf` with a 301 to the new HTML page.

A legacy row is "bridged" by reading that 301 (one request, redirects not
followed) and stamping, add-only, the new page in `alt_source_urls` and the
new PDF in `alt_urls` (Storage.stamp_alt_urls: sidecar-locked, never touches
`document_url` / `doc_id`). Afterwards the Drupal walker recognises the
speech as known (is_known_source_url / is_known_url) and never mints a
second doc_id, and `save()` can re-download the row from its alt URL.

Used twice: by `bis-sitemap` for the legacy rows near the Drupal floor
(Config.bis_drupal_floor - bis_bridge_margin_days), and by the one-shot
`bis-bridge` command for every legacy row (resumable: bridged rows are
skipped, stamps are flushed every Config.bis_bridge_flush_every rows).
"""
from __future__ import annotations

import html
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from typing import Iterable, Iterator, Optional
from urllib.parse import urljoin

from .sources.bis_speeches import speech_slug_date, speech_slug_tail
from .storage import Storage, normalize_url

#: The detail page of a legacy C1 row (the URL the bridge asks BIS about).
LEGACY_SOURCE_RE = re.compile(r"^https?://www\.bis\.org/review/r\d{6}[a-z]?\.htm$", re.I)
_REDIRECTS = (301, 302, 303, 307, 308)
STATUSES = ("resolved", "already_bridged", "not_found", "other_status", "mismatch",
            "errors")
#: a redirect whose slug date is further than this from the row's date is
#: a mismatch whatever the title says (real 2026 shifts: -45 to +29 days)
_MAX_SHIFT_DAYS = 366


def _words(text: str) -> set[str]:
    text = html.unescape(text)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = text.lower().replace("\u2019", "'")
    # both spellings of an elided word: "china's" -> chinas, "l'economie" -> economie
    return (set(re.findall(r"[a-z0-9]+", text.replace("'", "")))
            | set(re.findall(r"[a-z0-9]+", text)))


def title_match(speech_url: str, title: str) -> float:
    """Share of a speech page's slug words (after the date) found in a
    legacy row's title (the part after "Speaker: "); 0.0 if not a speech
    page. Accents, HTML entities and apostrophes are folded."""
    tail = speech_slug_tail(speech_url)
    if not tail:
        return 0.0
    slug = {w for w in tail.split("-") if w}
    if not slug:
        return 0.0
    words = _words(title.split(": ", 1)[-1])
    return len(slug & words) / len(slug)


class TwinIndex:
    """Known Drupal speech pages by (bank, slug tail) -> [(slug date, owner)].

    `owner` is the doc_id of the row that holds the page (as `source_url`
    or in `alt_source_urls`). Used by bis-sitemap to recognise a second
    /speeches/ node of a speech it already has (Config.bis_twin_days)."""

    def __init__(self, span_days: int, min_match: float = 0.5):
        self.span = span_days
        self.min_match = min_match
        self._by: dict[tuple[str, str], list[tuple[date, str]]] = {}
        self._legacy: dict[str, list[tuple[date, str, str]]] = {}

    def add_legacy(self, bank: str, day: str, title: str, doc_id: str) -> None:
        """A legacy row the bridge could not link (404, wrong redirect,
        error): it owns a Drupal page of the same bank whose slug date is
        within the span and whose slug words match its title."""
        try:
            d = date.fromisoformat((day or "")[:10])
        except ValueError:
            return
        self._legacy.setdefault(bank, []).append((d, title, doc_id))

    def add(self, bank: str, url: str, doc_id: str) -> None:
        tail, d = speech_slug_tail(url), speech_slug_date(url)
        if tail and d:
            self._by.setdefault((bank, tail), []).append((d, doc_id))

    def add_rows(self, rows: Iterable[dict]) -> None:
        for row in rows:
            if row.get("doc_type") != "C1":
                continue
            for u in [row.get("source_url") or "", *(row.get("alt_source_urls") or [])]:
                if "/speeches/" in u:
                    self.add(row.get("source_code", ""), u, row["doc_id"])

    def owner(self, bank: str, url: str) -> Optional[str]:
        tail, d = speech_slug_tail(url), speech_slug_date(url)
        if not tail or not d:
            return None
        owner = next((o for od, o in self._by.get((bank, tail), [])
                      if abs((od - d).days) <= self.span), None)
        if owner is None:
            owner = next((o for od, t, o in self._legacy.get(bank, [])
                          if abs((od - d).days) <= self.span
                          and title_match(url, t) >= self.min_match), None)
        return owner


def is_bridged(row: dict) -> bool:
    """True when a Drupal speech page is already stamped on the row."""
    return any("/speeches/" in (u or "") for u in row.get("alt_source_urls") or [])


def _row_date(row: dict) -> Optional[date]:
    raw = row.get("date") or ""
    try:
        return date.fromisoformat(raw[:10]) if raw else None
    except ValueError:
        return None


def legacy_rows(storage: Storage, *, min_date: Optional[date] = None,
                banks: Optional[set[str]] = None,
                years: Optional[tuple[int, int]] = None) -> Iterator[dict]:
    """Legacy C1 rows (a /review/ detail page as `source_url`).

    `min_date` keeps rows dated on/after it (undated rows are then left
    out); `years` = (first, last) keeps rows whose date year is in range;
    `banks` restricts to those manifests."""
    for code in sorted(banks) if banks else [None]:
        for row in storage.iter_manifest(code):
            if row.get("doc_type") != "C1":
                continue
            if not LEGACY_SOURCE_RE.match(row.get("source_url") or ""):
                continue
            d = _row_date(row)
            if min_date is not None and (d is None or d < min_date):
                continue
            if years is not None and (d is None or not years[0] <= d.year <= years[1]):
                continue
            yield row


def resolve_legacy(fetcher, htm_url: str, retries: int = 1) -> tuple[str, Optional[str], str]:
    """Ask BIS where a legacy page went: (status, new detail URL, info).

    status: "resolved" (a redirect to a dated /speeches/ page), "not_found"
    (404/410), "other_status" (any other answer, incl. a redirect elsewhere)
    or "error" (5xx, network). An error is retried up to `retries` attempts
    in all, with backoff 1 s, 2 s, ... (the HEAD itself never retries)."""
    status, info = "error", ""
    for attempt in range(max(1, retries)):
        if attempt:
            time.sleep(2 ** (attempt - 1))
        try:
            r = fetcher.head(htm_url, allow_redirects=False)
        except Exception as exc:  # noqa: BLE001 - retried, then reported
            info = f"{type(exc).__name__}: {exc}"[:200]
            continue
        code = r.status_code
        if code in _REDIRECTS:
            loc = urljoin(htm_url, r.headers.get("Location", "")).split("?", 1)[0]
            if speech_slug_date(loc) is not None:
                return "resolved", loc, str(code)
            return "other_status", None, f"{code} -> {loc}"[:200]
        if code in (404, 410):
            return "not_found", None, str(code)
        if code >= 500:
            info = str(code)
            continue
        return "other_status", None, str(code)
    return status, None, info


@dataclass
class BridgeResult:
    counts: dict[str, int] = field(default_factory=lambda: {k: 0 for k in STATUSES})
    #: rows not resolved: {doc_id, bank, date, source_url, status, detail}
    unresolved: list[dict] = field(default_factory=list)
    #: new URLs learnt this run (normalised), stamped or not (dry-run)
    detail_urls: set[str] = field(default_factory=set)
    pdf_urls: set[str] = field(default_factory=set)
    #: (doc_id, bank, new detail URL) of every row resolved this run
    resolved_rows: list[tuple[str, str, str]] = field(default_factory=list)
    #: newest date among the rows examined (the overlap guard's anchor)
    max_legacy_date: Optional[date] = None


def bridge(storage: Storage, fetcher, rows: Iterable[dict], *, write: bool,
           flush_every: Optional[int] = None, progress_every: int = 0) -> BridgeResult:
    """Resolve and (with `write`) stamp each legacy row; see module doc."""
    flush_every = flush_every or storage.cfg.bis_bridge_flush_every
    res = BridgeResult()
    stamps: dict[str, list[str]] = {}
    sources: dict[str, list[str]] = {}

    def flush() -> None:
        if write and stamps:
            storage.stamp_alt_urls(dict(stamps), dict(sources))
        stamps.clear()
        sources.clear()

    min_match = storage.cfg.bis_bridge_min_title_match

    def handle(row: dict, status: str, detail: Optional[str], info: str) -> None:
        if status == "resolved":
            score = title_match(detail, row.get("title") or "")
            new_d, old_d = speech_slug_date(detail), _row_date(row)
            shift = abs((new_d - old_d).days) if new_d and old_d else 0
            if score < min_match or shift > _MAX_SHIFT_DAYS:
                status, info = "mismatch", (f"-> {detail} (title match "
                                            f"{score:.2f}, {shift} d)")
                detail = None
        if status == "resolved":
            res.counts["resolved"] += 1
            res.detail_urls.add(normalize_url(detail))
            res.pdf_urls.add(normalize_url(detail + ".pdf"))
            res.resolved_rows.append((row["doc_id"], row.get("source_code", ""), detail))
            stamps[row["doc_id"]] = [detail + ".pdf"]
            sources[row["doc_id"]] = [detail]
            if len(stamps) >= flush_every:
                flush()
            return
        res.counts["errors" if status == "error" else status] += 1
        res.unresolved.append({
            "doc_id": row["doc_id"], "bank": row.get("source_code", ""),
            "date": row.get("date") or "", "title": row.get("title") or "",
            "source_url": row["source_url"],
            "status": status, "detail": info,
        })

    retries = storage.cfg.max_retries
    deferred: list[dict] = []
    for n, row in enumerate(rows, 1):
        d = _row_date(row)
        if d is not None and (res.max_legacy_date is None or d > res.max_legacy_date):
            res.max_legacy_date = d
        if is_bridged(row):
            res.counts["already_bridged"] += 1
            continue
        status, detail, info = resolve_legacy(fetcher, row["source_url"], retries=retries)
        if status == "error":
            deferred.append(row)     # second chance at the end of the pass
        else:
            handle(row, status, detail, info)
        if progress_every and n % progress_every == 0:
            print(f"[bis-bridge] {n} rows: {res.counts}", file=sys.stderr, flush=True)
    for row in deferred:
        handle(row, *resolve_legacy(fetcher, row["source_url"], retries=retries))
    flush()
    return res
