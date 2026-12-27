"""Wayback Machine (archive.org) recovery for documents whose official URL is
dead (HTTP 404 / removed).

The archived copy is the issuing bank's OWN original PDF — retrieved via the
`<timestamp>id_/` raw-snapshot form (returns the original bytes, not the
archive.org HTML wrapper). Used strictly as a last-resort source for official
PDFs the bank has since taken offline (e.g. pre-2008 Bank of England working
papers). Records are marked `provenance="wayback"` so the recovery is auditable.
"""
from __future__ import annotations

import json
from typing import Optional
from urllib.parse import quote, urldefrag

from ..http import Fetcher
from .recovery import Source

CDX = "http://web.archive.org/cdx/search/cdx"


def _cdx_target(url: str) -> str:
    """The target URL as a CDX `url=` query value: its fragment dropped, then
    fully percent-encoded (`safe=""`, so `/`, `:`, `?`, `&`, `%` and spaces
    are all escaped).

    Interpolated raw (issue #24), a target's own `&` split it into extra
    top-level CDX parameters (every Bank of England media URL ends in
    `?la=en&hash=...`), a `#` cut the request at the fragment, and the callers'
    blanket `except` reported the garbled query as "not archived". The Fetcher
    sends a built query as given, so the encoding has to happen here. The
    fragment (`#toc3` on an ECB row) is client-side: never sent to a server,
    so archive.org indexes the URL without it, and an encoded `%23toc3` would
    only make the exact-URL match miss. `raw_url` keeps the original URL."""
    return quote(urldefrag(url).url, safe="")


def cdx_pdfs(fetcher: Fetcher, url_prefix: str,
             mimetype: str = "application/pdf") -> list[tuple[str, str]]:
    """Return [(original_url, timestamp)] for archived docs under `url_prefix`.

    One CDX query, collapsed to the latest unique snapshot per URL (HTTP 200,
    filtered to `mimetype`, e.g. "application/pdf" or "text/html"). The prefix
    is percent-encoded (`_cdx_target`); prefix matching is the `matchType`
    parameter, never a `*` appended to the URL.
    """
    q = (f"{CDX}?url={_cdx_target(url_prefix)}&matchType=prefix&filter=statuscode:200"
         f"&filter=mimetype:{mimetype}&collapse=urlkey"
         f"&output=json&fl=original,timestamp")
    try:
        rows = json.loads(fetcher.get_text(q))
    except Exception:
        return []
    if not rows or rows[0][:1] == ["original"]:
        rows = rows[1:]  # drop header row
    return [(r[0], r[1]) for r in rows if len(r) >= 2]


def raw_url(original: str, timestamp: str) -> str:
    """The raw-snapshot URL that serves the ORIGINAL bytes (note the `id_`)."""
    return f"https://web.archive.org/web/{timestamp}id_/{original}"


def first_capture(fetcher: Fetcher, url: str) -> Optional[str]:
    """Earliest 200 snapshot timestamp (YYYYMMDDhhmmss) for an EXACT url, else None.

    CDX returns captures in ascending time order, so ``limit=1`` is the first one.
    No mimetype filter (a paper's landing page is HTML). The first archive of a
    document is an upper bound on its publication date — for date recovery
    (DATE_RECOVERY.md rung 1) we accept it only when it lands in the paper's
    RePEc month (the caller enforces that month constraint).
    """
    q = (f"{CDX}?url={_cdx_target(url)}&filter=statuscode:200"
         f"&output=json&fl=timestamp&limit=1")
    try:
        rows = json.loads(fetcher.get_text(q))
    except Exception:
        return None
    rows = [r for r in rows if r and r[0] != "timestamp"]
    return rows[0][0] if rows else None


def latest_capture(fetcher: Fetcher, url: str,
                   mimetype: str = "application/pdf") -> Optional[str]:
    """Latest HTTP-200 snapshot timestamp (YYYYMMDDhhmmss) for an EXACT url, else
    None. Mirrors `first_capture`'s exact-url style (no `matchType=prefix` — a
    prefix match would bleed in unrelated documents sharing the path).

    `limit=-1` asks CDX for the tail of the resultset (most recent capture) —
    same convention `wayback_for_url` already relied on. Filtered to `mimetype`
    (default the PDF the recovery flows care about).
    """
    q = (f"{CDX}?url={_cdx_target(url)}&filter=statuscode:200&filter=mimetype:{mimetype}"
         f"&output=json&fl=timestamp&limit=-1")
    try:
        rows = json.loads(fetcher.get_text(q))
    except Exception:
        return None
    rows = [r for r in rows if r and r[0] != "timestamp"]
    return rows[0][0] if rows else None


def pdf_captures(fetcher: Fetcher, url: str, *, max_captures: int) -> list[str]:
    """Timestamps of the HTTP-200 PDF captures of ONE exact url, newest first.

    Exact-url query like `latest_capture` (no prefix match). Captures whose
    CDX `digest` (the payload hash) was already seen in a NEWER capture are
    dropped: the same bytes would pass or fail the content check the same
    way, so fetching them again only costs time. At most `max_captures`
    timestamps are returned (the newest ones). Feed them to `raw_url`.

    Unlike its siblings, a failed or unparsable CDX query RAISES instead of
    returning nothing: `replace-artifact` reports "CDX unreachable" and "no
    capture" differently, because the first one is worth a retry from a host
    that can reach archive.org."""
    if max_captures < 1:
        raise ValueError("max_captures must be >= 1")
    q = (f"{CDX}?url={_cdx_target(url)}&filter=statuscode:200&filter=mimetype:application/pdf"
         f"&output=json&fl=timestamp,digest")
    rows = json.loads(fetcher.get_text(q) or "[]")
    rows = [r for r in rows if r and r[0] != "timestamp"]
    rows.sort(key=lambda r: r[0], reverse=True)
    out: list[str] = []
    seen: set[str] = set()
    for r in rows:
        digest = r[1] if len(r) > 1 else ""
        if digest and digest in seen:
            continue
        seen.add(digest)
        out.append(r[0])
        if len(out) >= max_captures:
            break
    return out


class CdxUnavailable(RuntimeError):
    """The CDX index could not be read (network error, an HTTP error, or an
    answer that is not CDX JSON, such as archive.org's "Temporarily Offline"
    page). Never the same as "no capture" (TASK-175, spec §5.5)."""


def _cdx_rows(fetcher, query: str) -> list[list[str]]:
    try:
        text = fetcher.get_text(query)
    except Exception as exc:  # noqa: BLE001 - every failure is "unavailable"
        raise CdxUnavailable(f"CDX unreachable: {exc}") from exc
    try:
        rows = json.loads(text) if (text or "").strip() else []
    except ValueError as exc:
        raise CdxUnavailable(f"CDX answer is not JSON: {(text or '')[:80]!r}") from exc
    if not isinstance(rows, list):
        raise CdxUnavailable("CDX answer is not a list")
    return [r for r in rows[1:] if isinstance(r, list) and r] if rows else []


def pdf_captures_oldest(fetcher, url: str, *, max_captures: int,
                        mime: str = "application/pdf") -> list[tuple[str, str]]:
    """[(timestamp, digest)] of the HTTP-200 captures of ONE exact url,
    OLDEST first (TASK-175: the first published version, point-in-time).
    Per payload digest only the EARLIEST timestamp is kept, and the cap
    keeps the oldest `max_captures`. Raises CdxUnavailable when the index
    cannot be read; [] means archive.org answered with no capture. The
    newest-first `pdf_captures` (replace-artifact's `wayback`) is unchanged."""
    if max_captures < 1:
        raise ValueError("max_captures must be >= 1")
    q = (f"{CDX}?url={_cdx_target(url)}&filter=statuscode:200&filter=mimetype:{mime}"
         f"&output=json&fl=timestamp,digest")
    rows = sorted(_cdx_rows(fetcher, q), key=lambda r: r[0])
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for r in rows:
        digest = r[1] if len(r) > 1 else ""
        if digest and digest in seen:
            continue
        seen.add(digest)
        out.append((r[0], digest))
        if len(out) >= max_captures:
            break
    return out


def pdf_prefix_index(fetcher, prefix: str, *, mime: str = "application/pdf",
                     collapse_urlkey: bool = False) -> list[tuple[str, str, str]]:
    """[(original, timestamp, digest)] of every HTTP-200 `mime` capture under
    `prefix` (CDX prefix match), in CDX order. Unlike `cdx_pdfs`, a failure
    RAISES CdxUnavailable instead of returning []: the TASK-175 planner must
    not read "index unreadable" as "no old copy" (spec §5.5)."""
    q = (f"{CDX}?url={_cdx_target(prefix)}&matchType=prefix&filter=statuscode:200"
         f"&filter=mimetype:{mime}&output=json&fl=original,timestamp,digest"
         + ("&collapse=urlkey" if collapse_urlkey else ""))
    return [(r[0], r[1] if len(r) > 1 else "", r[2] if len(r) > 2 else "")
            for r in _cdx_rows(fetcher, q)]


def wayback_for_url(fetcher: Fetcher, url: str) -> Optional[str]:
    """Latest archived PDF snapshot (raw-bytes URL) for ONE exact url, or None.

    For sources with opaque paths (e.g. riksbank.com/upload/<id>/...) where a CDX
    prefix can't isolate the right documents, we query the exact url instead.
    """
    ts = latest_capture(fetcher, url)
    return raw_url(url, ts) if ts else None


class WaybackSource(Source):
    """Recover official PDFs a bank took offline — the canonical `Source` example.

    Enumerates archived PDFs under `url_prefix` (CDX); each record's `document_url` is
    the original (dead) bank URL (citation + stable id) and `alt_urls` carries the
    Wayback raw snapshot Storage actually downloads. Date is the year in the URL.
    """

    def __init__(self, bank_code, url_prefix, doc_type, title_fn=None):
        self.bank_code, self.url_prefix = bank_code, url_prefix
        self.doc_type, self.title_fn = doc_type, title_fn
        self.label = f"wayback:{bank_code}"

    def items(self, fetcher, storage):
        import re
        from datetime import date
        from ..models import DocRecord
        for original, ts in cdx_pdfs(fetcher, self.url_prefix):
            y = re.search(r"/(19|20)\d{2}/", original)
            d = date(int(original[y.start() + 1:y.start() + 5]), 1, 1) if y else None
            title = self.title_fn(original) if self.title_fn else original.rsplit("/", 1)[-1]
            yield DocRecord(
                bank_code=self.bank_code, doc_type=self.doc_type, title=title,
                document_url=original, alt_urls=[raw_url(original, ts)], date=d,
                provenance="wayback", mime_type="application/pdf",
                # Only the year in the archived URL is known (or nothing).
                date_precision="year" if d else None, date_source="wayback",
            )
