"""BIS speech discovery via the Drupal XML sitemap  ->  DocRecord(C1).

Since mid-2026 bis.org is a Drupal site (chantier R13). Its sitemap is a
"Simple XML Sitemap" tree: `/sitemap.xml` (index) -> `/default/sitemap.xml`
(index of `?page=N`) -> `<urlset>` pages of ~3.5 MB. Speeches live at
`/speeches/YYYYMMDD-<slug>` (detail page). The page's PDF button, when
there is one, gives the PDF (usually `<detail>.pdf`); most speeches
published since the move have no PDF: their text is the page itself.

Strategy (BISSpeechIndex.discover):
  1. Follow every <sitemapindex> entry down to the <urlset> pages.
  2. Keep dated English speech pages (`/speeches/YYYYMMDD-<slug>`).
  3. Window on the slug date, never below Config.bis_drupal_floor.
  4. Fetch the detail page: citation_* metadata (title, speaker, BIS
     publication date), description -> institution -> bank_code, PDF
     button. Without a PDF the record is the HTML page itself.

Identity: the C1 corpus before the move holds `/review/rYYMMDDx.pdf` URLs
(doc_id = sha1(bank|C1|url)); those rows are bridged to their new URLs by
cb_corpus/bis_bridge.py so the walker skips them instead of minting a
second doc_id. Fail loud: an index that reaches no page, a sitemap with no
speech, or a newest speech older than Config.bis_fresh_days is recorded as
a truncation (the 2026-08 move went unnoticed for four months at rc 0).

The pre-2026 helpers (parse_sitemap_index, parse_year_sitemap,
speeches_for_year: yearly `sitemap_documents_YYYY.xml`, now 404) are kept
for `reindex-from-disk --source bis-sitemap`, which replays legacy URLs.

robots.txt disallows neither `/speeches/` nor the sitemap. Requests carry
the honest crawler User-Agent and go through the Fetcher's per-host throttle.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable, Iterator, Optional
from urllib.parse import urlunsplit, urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup

from ..banks import bank_for_bis_institution
from ..config import Config
from ..http import Fetcher
from ..models import DocRecord
from ..runreport import SourceStats
from ..taxonomy import DocType

BIS_BASE = "https://www.bis.org"
SITEMAP_INDEX = BIS_BASE + "/sitemap.xml"

_YEAR_SITEMAP_RE = re.compile(r"sitemap_documents_(\d{4})\.xml$")
_REVIEW_PDF_RE = re.compile(r"^https?://[^/]+/review/r(\d{6})[a-z]?\.pdf$", re.I)
# A dated English speech page on the Drupal site. Language variants
# (/fr/speeches/, /es/...) and listing pages (/speeches/central-bank) do not
# match; neither does any query string.
# Capitals occur: BIS writes currency signs as EUR / PS ("a-EUR2-coin").
SPEECH_PAGE_RE = re.compile(r"^https://www\.bis\.org/speeches/(\d{8})-[A-Za-z0-9-]+$")
# The blocks holding a speech page's action buttons (PDF, share, mail).
_BLOCKS = ".hero-publication__buttons, .publication-body__buttons"
_BUTTONS = ".hero-publication__buttons a[href], .publication-body__buttons a[href]"
_BLOCK_ITEMS = (".hero-publication__buttons a, .hero-publication__buttons button, "
                ".publication-body__buttons a, .publication-body__buttons button")
_BIS_HOSTS = ("www.bis.org", "bis.org")
# A button labelled with the word PDF ("PDF (5 Pages)" today; "Download PDF")
_PDF_WORD = re.compile(r"\bpdf\b", re.I)
# A complete sitemap document ends with its closing tag (comments allowed).
_CLOSED_RE = re.compile(r"</(?:urlset|sitemapindex)>\s*(?:<!--.*?-->\s*)*\Z", re.S)
# Sitemap index depth cap (root -> default -> pages is 2 today).
_MAX_SITEMAP_DEPTH = 3


@dataclass
class BISSpeechMeta:
    document_url: str
    detail_url: str
    date: Optional[date]


def _parse_slug_date(yymmdd: str) -> Optional[date]:
    """Parse the 6-digit slug from a /review/rYYMMDDx.pdf URL.

    BIS speeches archive starts in 1996, so yy>=90 maps to 19yy and yy<90 to
    20yy. Returns None on malformed input.
    """
    try:
        yy, mm, dd = int(yymmdd[:2]), int(yymmdd[2:4]), int(yymmdd[4:6])
    except ValueError:
        return None
    yyyy = 1900 + yy if yy >= 90 else 2000 + yy
    try:
        return date(yyyy, mm, dd)
    except ValueError:
        return None


def parse_sitemap_index(xml: str) -> list[tuple[int, str]]:
    """Return (year, sitemap_url) pairs from the BIS sitemap index."""
    soup = BeautifulSoup(xml, "xml")
    out: list[tuple[int, str]] = []
    for sm in soup.find_all("sitemap"):
        loc = sm.find("loc")
        if loc is None:
            continue
        url = loc.get_text(strip=True)
        m = _YEAR_SITEMAP_RE.search(url)
        if m:
            out.append((int(m.group(1)), url))
    return sorted(out)


def parse_year_sitemap(xml: str) -> list[BISSpeechMeta]:
    """Extract speech entries (PDF URL + date) from a year's sitemap."""
    soup = BeautifulSoup(xml, "xml")
    out: list[BISSpeechMeta] = []
    for u in soup.find_all("url"):
        loc = u.find("loc")
        if loc is None:
            continue
        pdf = loc.get_text(strip=True)
        m = _REVIEW_PDF_RE.match(pdf)
        if not m:
            continue
        d = _parse_slug_date(m.group(1))
        detail = pdf[:-4] + ".htm"
        out.append(BISSpeechMeta(document_url=pdf, detail_url=detail, date=d))
    return out


# Event-introducer markers that separate the SPEAKER half of a BIS description
# ("Speech by X, Governor of the Bank of Y") from the EVENT half ("at the Z
# conference, organised by ..."). The speaker's institution is always before
# the first such marker.
_SPEAKER_END_RE = re.compile(
    r"\s+(?:at|during|to|before|in|on|hosted by|organised by|organized by"
    r"|sponsored by|via|by videoconference|by video conference)\s+",
    re.I,
)


def _guess_institution(text: str) -> str:
    """Map a free-text description to a known BIS-63 institution label.

    Looks only in the SPEAKER half of the description (the text before the
    first event-introducer like "at" / "organised by"). Picks the LONGEST
    registry label (primary OR historical/renamed alias) that matches, accent-
    and apostrophe-insensitively. Returns the bank's PRIMARY label, or "".
    """
    from ..banks import match_bis_institution
    if not text:
        return ""
    m = _SPEAKER_END_RE.search(text)
    head = text[:m.start()] if m else text
    return match_bis_institution(head)


def parse_detail(html: str) -> tuple[str, str]:
    """Return (title, institution_text) from a speech detail page.

    Uses <meta og:title> for the title and <meta og:description> for the
    institution-bearing free text. Both fields are stable on bis.org.
    """
    soup = BeautifulSoup(html, "lxml")
    title = ""
    desc = ""
    for m in soup.find_all("meta"):
        prop = (m.get("property") or m.get("name") or "").lower()
        if prop == "og:title":
            title = (m.get("content") or "").strip()
        elif prop == "og:description":
            desc = (m.get("content") or "").strip()
    return title, desc


def parse_sitemap_xml(xml: str) -> tuple[list[str], list[str]]:
    """Split one sitemap document into (child sitemap URLs, page URLs).

    A <sitemapindex> yields children only, a <urlset> page URLs only; any
    other document yields ([], [])."""
    soup = BeautifulSoup(xml, "xml")
    children: list[str] = []
    locs: list[str] = []
    for sm in soup.find_all("sitemap"):
        loc = sm.find("loc")
        if loc is not None and loc.get_text(strip=True):
            children.append(loc.get_text(strip=True))
    for u in soup.find_all("url"):
        loc = u.find("loc")
        if loc is not None and loc.get_text(strip=True):
            locs.append(loc.get_text(strip=True))
    return children, locs


def speech_slug_tail(url: str) -> Optional[str]:
    """The slug after the date of a dated English speech page, else None
    (`/speeches/20260701-new-landscape-x` -> `new-landscape-x`)."""
    m = SPEECH_PAGE_RE.match(url)
    return url.rsplit("/", 1)[1][9:] if m else None


def speech_slug_date(url: str) -> Optional[date]:
    """The YYYYMMDD date of a dated English speech page, else None."""
    m = SPEECH_PAGE_RE.match(url)
    if not m:
        return None
    raw = m.group(1)
    try:
        return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
    except ValueError:
        return None


@dataclass
class SpeechDetail:
    title: str
    author: str
    publication_date: Optional[date]
    description: str
    pdf_url: Optional[str]          # None: BIS publishes no PDF of this speech
    #: several different PDFs behind the buttons, none of them `<page>.pdf`
    pdf_ambiguous: bool = False
    #: the page holds its PDF button blocks (present even when BIS has no
    #: PDF); False = the markup changed and "no PDF" cannot be trusted
    buttons_found: bool = True
    #: an element of the button blocks is labelled "PDF..." but yields no
    #: BIS PDF URL (the button changed shape): "no PDF" cannot be trusted
    pdf_unreadable: bool = False


def _speech_pdfs(soup: BeautifulSoup, detail_url: str) -> list[str]:
    """The speech's own PDF(s) on its page, best first: `<page>.pdf` when
    the page links it, else the BIS PDFs behind the page's buttons.

    `<page>.pdf` is not assumed: 168 of the 249 speeches of the 2026-12-10
    backfill had none (404). Checked on those 249 pages: one PDF behind the
    buttons of 86 (5 under another slug or date), none on 163. Other PDF
    links are annexes, slides or a related speech: never taken."""
    def pdfs(links) -> list[str]:
        out = []
        for a in links:
            url = urldefrag(urljoin(detail_url, a["href"].strip())).url
            parts = urlsplit(url)
            if (parts.scheme.lower() in ("http", "https")
                    and (parts.hostname or "") in _BIS_HOSTS
                    and parts.path.lower().endswith(".pdf")):
                # one spelling of BIS's host, so a PDF URL (doc_id) never
                # depends on how a page happens to write its link
                out.append(urlunsplit(("https", "www.bis.org", parts.path,
                                       parts.query, "")))
        return list(dict.fromkeys(out))
    own = detail_url + ".pdf"
    if own in pdfs(soup.select("a[href]")):
        return [own]
    return pdfs(soup.select(_BUTTONS))


def parse_detail_meta(html: str, detail_url: str) -> SpeechDetail:
    """Metadata of a Drupal speech page (`/speeches/YYYYMMDD-<slug>`).

    citation_title / citation_author / citation_publication_date (BIS's
    publication date, = the slug date on the pages seen 2026-12-10), the
    description (og:description: "Speech by Mr X, Governor of the Bank of
    Y, at ...") and the speech's PDF if BIS publishes one (_speech_pdfs)."""
    soup = BeautifulSoup(html, "lxml")
    meta: dict[str, str] = {}
    for m in soup.find_all("meta"):
        key = (m.get("name") or m.get("property") or "").lower()
        if key and key not in meta:
            meta[key] = (m.get("content") or "").strip()
    pub: Optional[date] = None
    raw = meta.get("citation_publication_date", "")
    try:
        pub = date.fromisoformat(raw[:10]) if raw else None
    except ValueError:
        pub = None
    pdfs = _speech_pdfs(soup, detail_url)
    title = meta.get("citation_title") or meta.get("og:title", "")
    title = re.sub(r"\s*\|\s*Bank for International Settlements$", "", title)
    return SpeechDetail(
        title=title,
        author=meta.get("citation_author", ""),
        publication_date=pub,
        description=meta.get("description") or meta.get("og:description", ""),
        pdf_url=pdfs[0] if pdfs else None,
        pdf_ambiguous=len(pdfs) > 1,
        buttons_found=bool(soup.select(_BLOCKS)),
        pdf_unreadable=not pdfs and any(
            _PDF_WORD.search(el.get("aria-label") or el.get("title")
                             or el.get_text(" ", strip=True))
            for el in soup.select(_BLOCK_ITEMS)),
    )


class BISSpeechIndex:
    """Discover C1 speeches from BIS's Drupal XML sitemap."""

    def __init__(self, fetcher: Optional[Fetcher] = None):
        self.fetcher = fetcher or Fetcher()
        self.detail_failures = 0
        #: speech pages whose detail fetch was attempted in this walk
        self.pages_examined = 0

    def list_years(self) -> list[tuple[int, str]]:
        xml = self.fetcher.get_text(SITEMAP_INDEX)
        return parse_sitemap_index(xml)

    def speeches_for_year(self, year: int,
                          sitemap_url: Optional[str] = None) -> list[BISSpeechMeta]:
        url = sitemap_url or f"{BIS_BASE}/sitemap_documents_{year}.xml"
        xml = self.fetcher.get_text(url)
        return parse_year_sitemap(xml)

    def _walk_sitemap(self, stats: Optional[SourceStats]) -> Optional[list[str]]:
        """Every page URL of the sitemap tree, following <sitemapindex>
        entries breadth-first (each URL fetched once, depth-capped).

        A dead root returns None (truncated, or raises without `stats`); a
        dead or cut child page is recorded as truncated and skipped."""
        seen: set[str] = set()
        locs: list[str] = []
        level = [SITEMAP_INDEX]
        pages = 0
        for depth in range(_MAX_SITEMAP_DEPTH + 1):
            nxt: list[str] = []
            for url in level:
                if url in seen:
                    continue
                seen.add(url)
                try:
                    xml = self.fetcher.get_text(url)
                except Exception as exc:
                    if stats is None:
                        raise
                    label = "sitemap index" if url == SITEMAP_INDEX else f"sitemap {url}"
                    stats.record_fetch_error(f"{label}: {exc}", truncated=True)
                    if url == SITEMAP_INDEX:
                        return None
                    continue
                if not _CLOSED_RE.search(xml):
                    # a 200 whose body was cut (proxy/CDN): use what parsed,
                    # but the night is not complete
                    self._fail(stats, f"sitemap {url}: body cut (no closing tag)")
                children, page_locs = parse_sitemap_xml(xml)
                if depth < _MAX_SITEMAP_DEPTH:
                    nxt.extend(children)
                if "<urlset" in xml:
                    pages += 1
                locs.extend(page_locs)
            level = nxt
            if not level:
                break
        if pages == 0:
            self._fail(stats, "BIS sitemap: no sitemap page reached from "
                              f"{SITEMAP_INDEX} (layout changed?)")
        return locs

    @staticmethod
    def _fail(stats: Optional[SourceStats], msg: str) -> None:
        if stats is None:
            raise RuntimeError(msg)
        stats.record_fetch_error(msg, truncated=True)

    def discover(self, since: Optional[date] = None,
                 until: Optional[date] = None,
                 only_banks: Optional[set[str]] = None,
                 max_per_year: Optional[int] = None,
                 skip_url: Optional[Callable[[str], bool]] = None,
                 stats: Optional[SourceStats] = None,
                 skip_source_url: Optional[Callable[[str], bool]] = None,
                 skip_before: Optional[date] = None,
                 today: Optional[date] = None,
                 twin_of: Optional[Callable[..., Optional[str]]] = None,
                 ) -> Iterator[DocRecord]:
        """Yield C1 DocRecords by walking the Drupal sitemap.

        `since`/`until` bound the slug date; `since` never goes below
        Config.bis_drupal_floor (older speeches belong to legacy /review/
        rows). `skip_before` (the bridge's overlap guard) drops every speech
        dated before it. `only_banks` restricts to the given bank_code set
        (still requires the detail-page fetch to know). `max_per_year` caps
        entries per slug year (smoke tests). `skip_url(pdf_url)` and
        `skip_source_url(detail_url)` short-circuit BEFORE the detail fetch
        (known speeches, incl. bridged legacy rows). `today` is for tests.
        `twin_of(bank_code, detail_url, date, speaker, title, description, pdf_url)`
        returns (owner doc_id, kind) when the corpus already holds that
        speech (pipeline._held_speech_hook), else None; such a page is
        skipped and counted under `kind` ("twin_page", "legacy_match" or
        "held_match"; "held_unreadable" is a fetch error, decided next run).
        Without the hook, twins between Drupal pages are left to Storage's
        sha256 dedup. A page whose institution maps to no bank is
        counted under `no_bank`. A page with no PDF yields the page itself
        (`document_url` = `source_url`, text/html); one whose buttons lead to
        several PDFs yields the first and is listed under `pdf_ambiguous`.
        `max_per_year` counts only the speeches
        examined (after the skip hooks).

        With `stats`, failures are isolated and recorded: a dead index or
        sitemap page and the fail-loud conditions (no page reached, 0 speech
        entries, newest speech older than Config.bis_fresh_days) are
        truncations; a dead detail page is a plain fetch error. Without
        `stats` they raise (library callers).
        """
        cfg = getattr(self.fetcher, "cfg", None) or Config()
        today = today or date.today()
        #: detail pages that failed (fetch or parse) in this walk; they feed
        #: the mass-failure rule of bis-sitemap (pipeline.mass_failure)
        self.detail_failures = 0
        #: speech pages whose detail fetch was attempted in this walk
        self.pages_examined = 0
        locs = self._walk_sitemap(stats)
        if locs is None:
            return
        dated = [(u, d) for u in dict.fromkeys(locs)
                 if (d := speech_slug_date(u)) is not None]
        if not dated:
            self._fail(stats, "BIS sitemap: 0 speech entries in "
                              f"{len(locs)} URLs (layout changed?)")
            return
        newest = max(d for _, d in dated)
        if (today - newest).days > cfg.bis_fresh_days:
            self._fail(stats, f"BIS sitemap: newest speech is {newest.isoformat()} "
                              f"(> {cfg.bis_fresh_days} d before {today.isoformat()})")

        lo = max(since, cfg.bis_drupal_floor) if since else cfg.bis_drupal_floor
        if skip_before and skip_before > lo:
            lo = skip_before
        per_year: dict[int, int] = {}
        for detail_url, slug_date in dated:
            if slug_date < lo or (until and slug_date > until):
                continue
            if skip_source_url is not None and skip_source_url(detail_url):
                continue
            if skip_url is not None and skip_url(detail_url + ".pdf"):
                continue
            if max_per_year:
                n = per_year.get(slug_date.year, 0)
                if n >= max_per_year:
                    continue
                per_year[slug_date.year] = n + 1
            self.pages_examined += 1
            try:
                html = self.fetcher.get_text(detail_url)
            except Exception as exc:
                if stats is None:
                    raise
                stats.record_fetch_error(f"detail {detail_url}: {exc}")
                self.detail_failures += 1
                continue
            meta = parse_detail_meta(html, detail_url)
            if meta.pdf_url is None and (not meta.buttons_found or meta.pdf_unreadable):
                # Every speech page holds its PDF button blocks, with or
                # without a PDF, and a PDF button links a BIS .pdf. Otherwise
                # "no PDF" is unknowable: saving the page as an HTML speech
                # would be silent and permanent. A truncation: rc 3 every
                # night until the parser is fixed (the page is not saved).
                why = ("a PDF button without a BIS PDF URL" if meta.buttons_found
                       else "no PDF button block")
                msg = f"detail {detail_url}: {why} (markup changed?)"
                if stats is None:
                    raise RuntimeError(msg)
                stats.record_fetch_error(msg, truncated=True)
                continue
            institution = (_guess_institution(meta.description)
                           or _guess_institution(meta.title))
            bank = bank_for_bis_institution(institution) if institution else None
            if bank is None:
                # BIS's own speeches, or a description wording we do not read
                if stats is not None:
                    stats.record_skip("no_bank", detail_url)
                continue
            if only_banks and bank.code not in only_banks:
                continue
            day = meta.publication_date or slug_date
            hit = (twin_of(bank.code, detail_url, day, meta.author, meta.title,
                           meta.description, meta.pdf_url)
                   if twin_of is not None else None)
            if hit is not None:
                owner, kind = hit
                if kind == "held_unreadable":
                    # a held page that may be this speech failed: decide next
                    # run rather than save a possible duplicate. A truncation,
                    # so a page that keeps failing is red every night, never
                    # a quiet loss (re-review of #51, I2).
                    if stats is not None:
                        stats.record_fetch_error(
                            f"detail {detail_url}: held page of {owner} unreadable "
                            f"tonight, decided next run", truncated=True)
                elif stats is not None:
                    stats.record_skip(kind, f"{detail_url} ~ {owner}")
                continue
            if meta.pdf_ambiguous and stats is not None:
                stats.record_skip("pdf_ambiguous", f"{detail_url} ~ {meta.pdf_url}")
            title = f"{meta.author}: {meta.title}" if meta.author and meta.title \
                else (meta.title or detail_url)
            yield DocRecord(
                bank_code=bank.code,
                doc_type=DocType.C1,
                title=title,
                document_url=meta.pdf_url or detail_url,
                source_url=detail_url,
                date=day,
                provenance="bis_index",
                mime_type="application/pdf" if meta.pdf_url else "text/html",
                date_precision="day",    # BIS publication date (YYYYMMDD slug)
            )


# --- legacy helpers (kept for backward-compatible tests) ----------------
def parse_listing(html: str, base_url: str = BIS_BASE) -> list:
    """Legacy fixture parser kept for the existing unit test only.

    The live BIS listing pages are now a React SPA — see BISSpeechIndex above
    for the real discovery path.
    """
    soup = BeautifulSoup(html, "lxml")
    items: list = []

    @dataclass
    class _LegacyItem:
        date: Optional[date]
        title: str
        institution: str
        detail_url: str
        document_url: Optional[str]

    def _legacy_parse_date(t: str) -> Optional[date]:
        from datetime import datetime as _dt
        for fmt in ("%d %b %Y", "%d %B %Y", "%Y-%m-%d"):
            try:
                return _dt.strptime(t.strip(), fmt).date()
            except ValueError:
                continue
        return None

    table = soup.find("table", class_="documentList") or soup.find("table")
    if table is None:
        return items
    for row in table.find_all("tr"):
        cells = row.find_all("td")
        if len(cells) < 2:
            continue
        date_cell = row.find("td", class_="item_date") or cells[0]
        title_cell = row.find("td", class_="title") or cells[-1]
        link = title_cell.find("a", href=True)
        if not link:
            continue
        info = title_cell.get_text(" ", strip=True)
        institution = _guess_institution(info)
        pdf_link = title_cell.find("a", href=lambda h: h and h.lower().endswith(".pdf"))
        pdf = urljoin(base_url, pdf_link["href"]) if pdf_link else None
        items.append(_LegacyItem(
            date=_legacy_parse_date(date_cell.get_text(strip=True)),
            title=link.get_text(strip=True),
            institution=institution,
            detail_url=urljoin(base_url, link["href"]),
            document_url=pdf,
        ))
    return items


def extract_pdf_url(detail_html: str, base_url: str = BIS_BASE) -> Optional[str]:
    """Find the original PDF link on a BIS speech detail page (legacy helper)."""
    soup = BeautifulSoup(detail_html, "lxml")
    link = soup.find("a", href=lambda h: h and h.lower().endswith(".pdf"))
    return urljoin(base_url, link["href"]) if link else None
