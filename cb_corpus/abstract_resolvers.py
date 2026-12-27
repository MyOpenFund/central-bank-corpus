"""TASK-175 (`abstract-pdfs`): one resolver per host family (spec §5.3).

`resolve(row, number, ctx)` reads the row's own page (politely, through
`ctx.fetcher`) and says where the paper's PDF can be found: live candidate
URLs in try order and every known URL form of the PDF for the Wayback index,
or a page to render, or why nothing can be said. It never judges the bytes:
the planner fetches the candidates and runs the paper check.

Families (rules file [hosts]): oar (Bank of Canada, through doi.org and the
repository's OAI-PMH interface; the record page itself is never requested)
and the generic link families (federalreserve, fraser, snb, rba, bdf, boe,
boj, bde: PDF links of the page, filtered by number and name). ecb rows are
genuine HTML documents: always rendered.
"""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from .abstract_rules import (PaperNumber, expand_url_forms, filename_carries, host_family,
                             is_non_paper, number_in, rewrite_host)
from .abstract_types import Resolution, ResolveCtx
from .http import decode_text
from .polite import FetchFailed, FetchRefused, Page
from .sources.wayback import CdxUnavailable, pdf_prefix_index

_PDF_IN_SOURCE = re.compile(r"""[^"'\s<>()]+\.pdf(?:\?[^"'\s<>()]*)?""", re.I)
_RECORD = re.compile(r"/record/(\d+)(?:[/?#]|$)")
_DEAD_STATUSES = (404, 410)


def _clean(url: str) -> str:
    """The URL with duplicate slashes in its path collapsed."""
    p = urlsplit(url)
    return p._replace(path=re.sub(r"/{2,}", "/", p.path)).geturl()


def _is_pdf_url(url: str) -> bool:
    try:
        return urlsplit(url).path.lower().endswith(".pdf")
    except ValueError:
        return False


def _dedupe(urls) -> list[str]:
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _pdf_links(page: Page) -> list[str]:
    """PDF links of an HTML page: <a href> first, then any .pdf path in the
    raw source (FRASER puts its file path in a script)."""
    html = decode_text(page.body)
    soup = BeautifulSoup(html, "lxml")
    found = []
    for a in soup.find_all("a", href=True):
        try:
            u = urljoin(page.final_url, a["href"])
        except ValueError:
            continue
        if _is_pdf_url(u):
            found.append(u)
    for m in _PDF_IN_SOURCE.finditer(html):
        try:
            found.append(urljoin(page.final_url, m.group(0)))
        except ValueError:
            continue
    return _dedupe(_clean(u) for u in found if u.lower().startswith("http"))


def _is_listing(page: Page, ctx: ResolveCtx) -> bool:
    if not page.redirected:
        return False
    path = urlsplit(page.final_url).path.rstrip("/")
    return path in [p.rstrip("/") for p in ctx.rules.g("listing_paths", [])]


def _keep(cands: list[str], number: PaperNumber, ctx: ResolveCtx) -> list[str]:
    rules = ctx.rules
    out = []
    for u in cands:
        if is_non_paper(u, rules):
            continue
        if number_in(number, rules) == "filename" and not filename_carries(number, u, rules):
            continue
        out.append(u)
    return out


def _decide(row: dict, number: Optional[PaperNumber], ctx: ResolveCtx, *, own_url: str,
            pdf_links: list[str], dead: bool, page_ok: bool, extra_forms=(),
            render_fallback=(), found_date=None, found_date_source=None) -> Resolution:
    """Common end of every PDF family: filter the candidates by number and
    name, add the URL forms, pick the kind."""
    alt = [_clean(u) for u in (row.get("alt_urls") or []) if _is_pdf_url(u)]
    own_pdf = [own_url] if _is_pdf_url(own_url) and not dead else []
    cands = _dedupe(own_pdf + alt + pdf_links)
    base = dict(found_date=found_date, found_date_source=found_date_source)
    if number is None:
        if cands:
            return Resolution("unresolved", reason="no-number", **base)
        if page_ok:
            return Resolution("render-page", render_urls=[row["document_url"]], **base)
        return Resolution("unresolved", reason="dead-page", dead=dead, **base)
    kept = _keep(cands, number, ctx)
    dead_own = [own_url, row["document_url"]] if dead and _is_pdf_url(own_url) else []
    forms = _dedupe(kept + list(extra_forms) + expand_url_forms(number, ctx.rules) + dead_own)
    if kept:
        return Resolution("pdf", candidates=kept, url_forms=forms, dead=dead,
                          render_fallback=list(render_fallback), **base)
    if dead:
        return Resolution("pdf", candidates=[], url_forms=forms, dead=True,
                          render_fallback=list(render_fallback), **base)
    if cands:
        return Resolution("unresolved", reason="no-matching-pdf", url_forms=forms, **base)
    if render_fallback:
        return Resolution("render-sections", render_urls=list(render_fallback), **base)
    if page_ok:
        return Resolution("render-page", render_urls=[row["document_url"]], **base)
    return Resolution("unresolved", reason="dead-page", dead=True, **base)


def _fetch_own(url: str, ctx: ResolveCtx) -> tuple[Optional[Page], bool, Optional[str]]:
    """(page, dead, refusal reason) for the row's own URL."""
    try:
        page = ctx.fetcher.fetch(url)
    except FetchRefused as exc:
        return None, False, exc.reason
    except FetchFailed as exc:
        if exc.status in _DEAD_STATUSES:
            return None, True, None
        return None, False, f"fetch-failed:{exc.status}"
    if _is_listing(page, ctx):
        return page, True, None
    return page, False, None


class _PaperPageFailed(Exception):
    """The paper's own page could not be read for a non-dead reason."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _paper_page(page: Page, ctx: ResolveCtx) -> tuple[list[str], list[str]]:
    """Old RBA abstract pages: follow "View the Paper" to the paper's own
    page; return its PDF links and its table of contents (the paper page,
    then the section pages under it, in order) as the render fallback."""
    soup = BeautifulSoup(decode_text(page.body), "lxml")
    texts = [t.lower() for t in ctx.rules.g("sections_link_text", [])]
    target = None
    for a in soup.find_all("a", href=True):
        label = " ".join(a.get_text().split()).lower()
        if any(t in label for t in texts):
            try:
                target = _clean(urljoin(page.final_url, a["href"]))
            except ValueError:
                continue
            break
    if target is None:
        return [], []
    try:
        paper = ctx.fetcher.fetch(target)
    except FetchRefused as exc:
        raise _PaperPageFailed(exc.reason)
    except FetchFailed as exc:
        if exc.status in _DEAD_STATUSES:
            return [], []
        raise _PaperPageFailed(f"fetch-failed:{exc.status}")
    base = urlsplit(paper.final_url).path
    sections = [target]
    psoup = BeautifulSoup(decode_text(paper.body), "lxml")
    for a in psoup.find_all("a", href=True):
        try:
            u = _clean(urljoin(paper.final_url, a["href"]))
            p = urlsplit(u)
        except ValueError:
            continue
        if p.path.startswith(base) and p.path != base and p.path.endswith(".html") \
                and not p.fragment:
            sections.append(u)
    return _pdf_links(paper), _dedupe(sections)


def _generic(row: dict, number, ctx: ResolveCtx, url: str) -> Resolution:
    page, dead, refused = _fetch_own(url, ctx)
    alt_pdfs = [u for u in (row.get("alt_urls") or []) if _is_pdf_url(u)]
    if refused and not alt_pdfs:
        return Resolution("unresolved", reason=refused)
    links: list[str] = []
    fallback: list[str] = []
    page_ok = page is not None and not dead
    if page_ok and page.mime == "application/pdf":
        links = [_clean(url)]
    elif page_ok:
        links = _pdf_links(page)
        if not links:
            try:
                links, fallback = _paper_page(page, ctx)
            except _PaperPageFailed as exc:
                return Resolution("unresolved", reason=exc.reason)
    return _decide(row, number, ctx, own_url=_clean(url), pdf_links=links, dead=dead,
                   page_ok=page_ok, render_fallback=fallback)


def _ca_index(ctx: ResolveCtx, number: PaperNumber) -> Optional[list[tuple[str, str, str]]]:
    """The old-file index entries of the upload years that can hold this
    paper (bulk years, its year, the next); None when one cannot be read."""
    years = set(ctx.rules.g("ca_bulk_upload_years", []))
    if number.year:
        years |= {number.year, number.year + 1}
    first = ctx.rules.g("ca_upload_first_year")
    if first:
        years = {y for y in years if y >= int(first)}
    out: list[tuple[str, str, str]] = []
    for y in sorted(years):
        if y in ctx.ca_index_errors:
            return None
        if y not in ctx.ca_index:
            prefix = ctx.rules.g("ca_old_forms_prefix").replace("{yyyy}", str(y))
            try:
                ctx.ca_index[y] = pdf_prefix_index(
                    ctx.fetcher, prefix, mime=ctx.rules.g("wayback_mime", "application/pdf"),
                    collapse_urlkey=True)
            except (CdxUnavailable, FetchRefused) as exc:
                ctx.ca_index_errors[y] = str(exc)
                return None
        out.extend(ctx.ca_index[y])
    return out


def _oar(row: dict, number, ctx: ResolveCtx, url: str) -> Resolution:
    try:
        hop = ctx.fetcher.fetch(url, allow_redirects=False)
    except FetchRefused as exc:
        return Resolution("unresolved", reason=exc.reason)
    except FetchFailed as exc:
        return Resolution("unresolved", reason=f"fetch-failed:{exc.status}")
    m = _RECORD.search(hop.headers.get("location", ""))
    if not m:
        return Resolution("unresolved", reason="oar-no-record")
    rules = ctx.rules
    oai = (f"{rules.g('oai_endpoint')}?verb=GetRecord&metadataPrefix=marcxml"
           f"&identifier={rules.g('oai_identifier_prefix')}{m.group(1)}")
    try:
        xml = ctx.fetcher.fetch(oai)
    except FetchRefused as exc:
        return Resolution("unresolved", reason=exc.reason)
    except FetchFailed as exc:
        return Resolution("unresolved", reason=f"oai-failed:{exc.status}")
    soup = BeautifulSoup(decode_text(xml.body), "xml")
    files, found = [], None
    for df in soup.find_all("datafield"):
        tag = df.get("tag")
        for sf in df.find_all("subfield"):
            code, text = sf.get("code"), (sf.get_text() or "").strip()
            if tag == "856" and code == "u" and _is_pdf_url(text):
                files.append(_clean(text))
            if tag == "269" and code == "a" and text and found is None:
                found = text
    source = "oar-269a" if found else None
    extra: list[str] = []
    if ctx.ca_old_forms == "required" and number is not None:
        index = _ca_index(ctx, number)
        if index is None:
            return Resolution("unresolved", reason="wayback-unavailable", found_date=found,
                              found_date_source=source,
                              notes=[f"ca index {y}: {e}" for y, e in ctx.ca_index_errors.items()])
        extra = [orig for orig, _ts, _d in index if filename_carries(number, orig, rules)]
    return _decide(row, number, ctx, own_url=url, pdf_links=_dedupe(files), dead=False,
                   page_ok=False, extra_forms=extra, found_date=found, found_date_source=source)


def resolve(row: dict, number: Optional[PaperNumber], ctx: ResolveCtx) -> Resolution:
    url = rewrite_host(str(row.get("document_url") or ""), ctx.rules)
    family = host_family(url, ctx.rules)
    if family == "ecb":
        return Resolution("render-page", render_urls=[row["document_url"]])
    if family == "oar":
        res = _oar(row, number, ctx, url)
    else:
        res = _generic(row, number, ctx, url)
    if url != row.get("document_url") and res.kind == "pdf":
        res.url_forms = _dedupe(res.url_forms + [row["document_url"]])
    return res
