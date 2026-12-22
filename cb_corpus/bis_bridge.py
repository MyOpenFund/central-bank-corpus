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

from .runreport import clip
from .sources.bis_speeches import speech_slug_date, speech_slug_tail
from .storage import Storage, normalize_url

#: The detail page of a legacy C1 row (the URL the bridge asks BIS about).
LEGACY_SOURCE_RE = re.compile(r"^https?://www\.bis\.org/review/r\d{6}[a-z]?\.htm$", re.I)
_REDIRECTS = (301, 302, 303, 307, 308)
STATUSES = ("resolved", "already_bridged", "not_found", "other_status", "mismatch",
            "unreadable", "errors")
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
    slug = {w for w in tail.lower().split("-") if w}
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
    """Title words that carry identity: stopwords out, digits kept
    ("day 1" and "day 2" differ)."""
    return {w for w in _words(text) if w not in _STOPWORDS}


_NAME_NOISE = frozenset("jr sr mr ms mrs dr prof sir dame and ii iii".split())


def _name_tokens(name: str) -> list[str]:
    text = html.unescape(name or "")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return [w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _NAME_NOISE]


def same_speaker(a: str, b: str) -> bool:
    """One name's last word is a word of the other: "Zhu Hexin" ~ "Hexin
    Zhu", "A Bailey and S Breeden" ~ "Andrew Bailey", "Tetangco, Jr" ~
    "Amando M Tetangco"."""
    ta, tb = _name_tokens(a), _name_tokens(b)
    return bool(ta and tb) and (ta[-1] in tb or tb[-1] in ta)


def same_title(a: str, b: str, min_match: float) -> bool:
    """Content words overlap (Jaccard) at least `min_match`."""
    wa, wb = _content_words(a), _content_words(b)
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= min_match


def norm_description(text: str) -> str:
    """A speech page's description in a comparable form (entities decoded,
    whitespace collapsed, case folded). It names speaker, event, place and
    delivery date: two Drupal pages of ONE speech share it (checked on the
    real 20260617/20260701-new-landscape and winter-olympics pairs), two
    distinct speeches with one title do not (BoJ Takata/Masu, 2026-09)."""
    return " ".join(html.unescape(text or "").split()).casefold()


class HeldIndex:
    """C1 rows the corpus already holds near the walk's window, to recognise
    their speech on a Drupal page the URL indexes do not know.

    A candidate has the same bank, speaker and title (content words,
    Config.bis_twin_min_match). Then:
    - a row that holds a Drupal page (bridged legacy row, or a row saved
      from Drupal) owns the page only if its CLOSEST held page is within
      Config.bis_twin_days and has the same description (fetched once per
      run): a "twin_page", stamped on the row (page + PDF) when writing;
    - a legacy row with no page (redirect gone or wrong, or not bridged yet)
      owns it within Config.bis_unbridged_match_days of its date: a
      "legacy_match", skipped and listed but never stamped, so a wrong
      match is not locked in.
    A twin (same description) wins over any fallback; among fallbacks the
    closest in date wins."""

    def __init__(self, cfg, describe):
        self.twin_days = cfg.bis_twin_days
        self.unbridged_days = cfg.bis_unbridged_match_days
        self.held_fallback_days = cfg.bis_held_fallback_days
        self.min_match = cfg.bis_twin_min_match
        # page URL -> ("ok", normalised description) | ("dead", None) for
        # 404/410 | ("transient", None) for any other failure
        self.describe = describe
        self._by_bank: dict[str, list[dict]] = {}
        self._by_id: dict[str, dict] = {}

    def add_rows(self, rows: Iterable[dict]) -> None:
        for row in rows:
            d = _row_date(row)
            speaker, sep, title = (row.get("title") or "").partition(": ")
            if d is None or not sep:
                continue
            pages = [u for u in [row.get("source_url") or "",
                                 *(row.get("alt_source_urls") or [])]
                     if speech_slug_date(u) is not None]
            e = {"doc_id": row["doc_id"], "speaker": speaker, "title": title,
                 "date": d, "pages": pages}
            self._by_id[row["doc_id"]] = e
            self._by_bank.setdefault(row.get("source_code", ""), []).append(e)

    def add_page(self, doc_id: str, detail_url: str) -> None:
        """A page resolved for `doc_id` in this run (not stamped in a dry run)."""
        e = self._by_id.get(doc_id)
        if e is not None and speech_slug_date(detail_url) is not None:
            e["pages"].append(detail_url)

    def owner(self, bank: str, day: Optional[date], speaker: str, title: str,
              description: str) -> Optional[tuple[str, str]]:
        """(doc_id, kind) or None. kind: "twin_page" (same description as a
        readable held page), "legacy_match" (legacy row with no page),
        "held_match" (held page gone, 404/410) or "held_unreadable" (held
        page failed tonight: the caller defers). A twin is preferred over
        any fallback, whatever its distance."""
        if day is None:
            return None
        cands = []
        for e in self._by_bank.get(bank, []):
            if not (same_speaker(e["speaker"], speaker)
                    and same_title(e["title"], title, self.min_match)):
                continue
            if e["pages"]:
                dist, page = min((abs((speech_slug_date(p) - day).days), p)
                                 for p in e["pages"])
                if dist <= self.twin_days:
                    cands.append((dist, 0, e, page))
            else:
                dist = abs((e["date"] - day).days)
                if dist <= self.unbridged_days:
                    cands.append((dist, 1, e, None))
        want = norm_description(description)
        fallback: Optional[tuple[str, str]] = None
        for dist, kind, e, page in sorted(cands, key=lambda c: (c[0], c[1])):
            if kind == 1:
                fallback = fallback or (e["doc_id"], "legacy_match")
                continue
            status, held = self.describe(page)
            if status == "ok":
                if want and held == want:
                    return e["doc_id"], "twin_page"
            elif dist <= self.held_fallback_days and fallback is None:
                # The held page cannot be read back. Gone for good (404/410:
                # BIS renamed or re-dated it): same bank, speaker and title
                # this close is taken as the held speech -- listed, never
                # stamped (an HTML speech has no sha256 backstop). Failing
                # tonight only: decide next run, never drop a speech on a
                # transient error.
                fallback = (e["doc_id"],
                            "held_match" if status == "dead" else "held_unreadable")
        return fallback


def held_rows(storage: Storage, *, min_date: Optional[date] = None,
              banks: Optional[set[str]] = None) -> Iterator[dict]:
    """C1 rows from BIS (a legacy /review/ page or a Drupal /speeches/ page
    as `source_url`) dated on/after `min_date`."""
    for code in sorted(banks) if banks else [None]:
        for row in storage.iter_manifest(code):
            if row.get("doc_type") != "C1":
                continue
            src = row.get("source_url") or ""
            if not (LEGACY_SOURCE_RE.match(src) or speech_slug_date(src) is not None):
                continue
            d = _row_date(row)
            if min_date is not None and (d is None or d < min_date):
                continue
            yield row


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
    (404/410), "other_status" (a redirect away from /speeches/),
    "unreadable" (a redirect into /speeches/ that does not parse: BIS
    changed its URL shape; permanent, listed, never retried) or "error":
    any other answer -- 5xx, network, 403/408/429 (a throttled or refused
    run must not pass as clean), a 2xx. Errors are retried up to `retries`
    attempts in all, with backoff 1 s, 2 s, ... (the HEAD never retries)."""
    status, info = "error", ""
    for attempt in range(max(1, retries)):
        if attempt:
            time.sleep(2 ** (attempt - 1))
        try:
            r = fetcher.head(htm_url, allow_redirects=False)
        except Exception as exc:  # noqa: BLE001 - retried, then reported
            info = clip(f"{type(exc).__name__}: {exc}", 200)
            continue
        code = r.status_code
        if code in _REDIRECTS:
            loc = normalise_location(htm_url, r.headers.get("Location", ""))
            if speech_slug_date(loc) is not None:
                return "resolved", loc, str(code)
            if "/speeches/" in loc:
                return "unreadable", None, f"{code} -> {loc}"[:200]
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
    breaker = storage.cfg.bis_bridge_max_consecutive_errors
    deferred: list[dict] = []
    consecutive = 0
    tripped = False
    for n, row in enumerate(rows, 1):
        d = _row_date(row)
        if d is not None and (res.max_legacy_date is None or d > res.max_legacy_date):
            res.max_legacy_date = d
        if is_bridged(row):
            res.counts["already_bridged"] += 1
            continue
        if tripped:
            # circuit breaker: BIS refuses or is down; do not hammer it
            handle(row, "error", None, f"not tried: {breaker} consecutive errors")
            continue
        status, detail, info = resolve_legacy(fetcher, row["source_url"], retries=retries)
        if status == "error":
            deferred.append(row)     # second chance at the end of the pass
            consecutive += 1
            if consecutive >= breaker:
                tripped = True
                print(f"[bis-bridge] {breaker} consecutive errors: stopping requests "
                      f"(last: {info})", file=sys.stderr, flush=True)
        else:
            consecutive = 0
            handle(row, status, detail, info)
        if progress_every and n % progress_every == 0:
            print(f"[bis-bridge] {n} rows: {res.counts}", file=sys.stderr, flush=True)
    for row in deferred:
        if tripped:
            handle(row, "error", None, "not retried: circuit breaker")
        else:
            handle(row, *resolve_legacy(fetcher, row["source_url"], retries=retries))
    flush()
    return res
