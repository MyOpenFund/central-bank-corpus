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
from urllib.parse import urljoin, urlsplit, urlunsplit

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


# Words that carry no identity in a speech title (Drupal slugs drop most
# of them; legacy titles keep them).
_STOPWORDS = frozenset(
    "a an and are as at by for from in into is it its of on or the to with "
    "about after before between during over under than that this these those "
    "we our us you your their his her".split())


def _content_words(text: str) -> set[str]:
    return {w for w in _words(text) if len(w) > 1 and w not in _STOPWORDS}


def _surname(name: str) -> str:
    text = html.unescape(name or "")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    words = re.findall(r"[a-z0-9]+", text.lower())
    return words[-1] if words else ""


def same_speech(speaker_a: str, title_a: str, speaker_b: str, title_b: str,
                min_match: float) -> bool:
    """Same speaker (surname) and the same title: the content words
    (stopwords out, accents/entities/apostrophes folded) overlap at least
    `min_match` in BOTH directions (Jaccard)."""
    sa, sb = _surname(speaker_a), _surname(speaker_b)
    if not sa or sa != sb:
        return False
    wa, wb = _content_words(title_a), _content_words(title_b)
    if not wa or not wb:
        return False
    return len(wa & wb) / len(wa | wb) >= min_match


class LegacyIndex:
    """Legacy C1 rows by bank, to recognise their speech on a Drupal page
    the bridge cannot see: a twin node (BIS serves some speeches twice) or
    the page of a row whose redirect is gone or wrong.

    A page belongs to a legacy row of the same bank when the speaker and
    the title are the same (`same_speech`, Config.bis_twin_min_match) and
    its date is within Config.bis_twin_days of the row's date. Twins
    between Drupal pages need no rule: their PDFs are byte-identical, so
    Storage's sha256 dedup keeps one row and stamps the other URL."""

    def __init__(self, span_days: int, min_match: float):
        self.span = span_days
        self.min_match = min_match
        self._by_bank: dict[str, list[tuple[set, str, str, str]]] = {}
        self._dates: dict[str, set] = {}

    def add_rows(self, rows: Iterable[dict]) -> None:
        """Index rows by their date AND the slug dates of their bridged
        Drupal pages (BIS re-dated some speeches by up to a month, and a
        twin node sits near the NEW date)."""
        for row in rows:
            dates = {d for d in [_row_date(row)] if d is not None}
            dates |= {d for u in row.get("alt_source_urls") or []
                      if (d := speech_slug_date(u)) is not None}
            speaker, _, title = (row.get("title") or "").partition(": ")
            if not dates or not title:
                continue
            self._dates[row["doc_id"]] = dates
            self._by_bank.setdefault(row.get("source_code", ""), []).append(
                (dates, speaker, title, row["doc_id"]))

    def add_page(self, doc_id: str, detail_url: str) -> None:
        """A Drupal page resolved for `doc_id` in this run (not stamped yet
        in a dry run): its slug date counts as one of the row's dates."""
        d = speech_slug_date(detail_url)
        if d is not None and doc_id in self._dates:
            self._dates[doc_id].add(d)

    def owner(self, bank: str, day: Optional[date], speaker: str,
              title: str) -> Optional[str]:
        if day is None:
            return None
        return next((doc_id for dates, sp, t, doc_id in self._by_bank.get(bank, [])
                     if min(abs((d - day).days) for d in dates) <= self.span
                     and same_speech(sp, t, speaker, title, self.min_match)), None)


def is_bridged(row: dict) -> bool:
    """True when a Drupal speech page AND its PDF are stamped on the row."""
    return (any("/speeches/" in (u or "") for u in row.get("alt_source_urls") or [])
            and any("/speeches/" in (u or "") and (u or "").endswith(".pdf")
                    for u in row.get("alt_urls") or []))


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


def normalise_location(base: str, location: str) -> str:
    """A redirect target in the walker's spelling: absolute, https,
    `www.bis.org`, no query, no fragment, no trailing slash."""
    parts = urlsplit(urljoin(base, location))
    host = (parts.hostname or "").lower()
    if host == "bis.org":
        host = "www.bis.org"
    scheme = "https" if host == "www.bis.org" else parts.scheme.lower()
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((scheme, host, path, "", ""))


def resolve_legacy(fetcher, htm_url: str, retries: int = 1) -> tuple[str, Optional[str], str]:
    """Ask BIS where a legacy page went: (status, new detail URL, info).

    status: "resolved" (a redirect to a dated /speeches/ page), "not_found"
    (404/410), "other_status" (a redirect away from /speeches/), or "error":
    any other answer -- 5xx, network, 403/408/429 (a throttled or refused
    run must not pass as clean), a 2xx, or a redirect into /speeches/ that
    does not parse (BIS changed its URL shape). Errors are retried up to
    `retries` attempts in all, with backoff 1 s, 2 s, ... (the HEAD itself
    never retries), except an unparsable /speeches/ redirect."""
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
            loc = normalise_location(htm_url, r.headers.get("Location", ""))
            if speech_slug_date(loc) is not None:
                return "resolved", loc, str(code)
            if "/speeches/" in loc:
                return "error", None, f"{code} -> unreadable speech URL {loc}"[:200]
            return "other_status", None, f"{code} -> {loc}"[:200]
        if code in (404, 410):
            return "not_found", None, str(code)
        info = str(code)
    return status, None, info


@dataclass
class BridgeResult:
    counts: dict[str, int] = field(default_factory=lambda: {k: 0 for k in STATUSES})
    #: rows not resolved: {doc_id, bank, date, source_url, status, detail}
    unresolved: list[dict] = field(default_factory=list)
    #: new URLs learnt this run (normalised), stamped or not (dry-run)
    detail_urls: set[str] = field(default_factory=set)
    pdf_urls: set[str] = field(default_factory=set)
    #: (doc_id, new detail URL) of every row resolved this run
    resolved_rows: list[tuple[str, str]] = field(default_factory=list)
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
            res.resolved_rows.append((row["doc_id"], detail))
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
