"""The text of an HTML-only BIS speech, without the site around it (TASK-74.1).

A BIS speech published only as a page (`https://www.bis.org/speeches/<slug>`,
no PDF) used to be stored as the whole page and printed to PDF from the live
URL: the site menu, the authors box and the related links (about a third of
the words) went into the text the RAG indexes. The speech itself is the
content of `article div.text__component` (Config.bis_speech_text_selector),
footnotes included. The line above it (who spoke, in what role, for which
institution, where and on which day: Config.bis_speech_occasion_selector) is
read by `speech_occasion`.

`speech_text_document` turns the fetched page into a small standalone HTML
document: the record's title, the occasion line, the record's date (labelled
as the one BIS gives), then that content, sanitised to text and a
few structural tags, with no attribute but `colspan`/`rowspan`, a marker meta
(MARKER) and a Content-Security-Policy that forbids every sub-resource. Only a
document carrying the marker may be printed by
htmlpdf.render_local_html_to_pdf (a local file, no network).
"""
from __future__ import annotations

import html
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, NavigableString, Tag
from bs4.element import Comment, Doctype, ProcessingInstruction, Declaration, CData

#: Version of the extraction, written into every generated document.
MARKER = "bis-speech-text v1"
_MARKER_META = f'<meta name="cb-corpus-extract" content="{MARKER}">'
_MARKER_RE = re.compile(rb'<meta name="cb-corpus-extract" content="bis-speech-text v\d+">')

_BIS_HOSTS = frozenset({"www.bis.org", "bis.org"})

#: Tags kept (without attributes, except _KEPT_ATTRS); any other tag is
#: unwrapped (its text kept) unless listed in _DROPPED.
_KEPT = frozenset({"p", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "blockquote",
                   "strong", "b", "em", "i", "sup", "sub", "br", "table", "thead",
                   "tbody", "tfoot", "tr", "th", "td", "caption"})
_KEPT_ATTRS = frozenset({"colspan", "rowspan"})
#: Tags removed with everything inside them (code, embedded or replaced
#: content, forms).
_DROPPED = frozenset({"script", "style", "noscript", "template", "iframe", "frame",
                      "frameset", "object", "embed", "applet", "img", "picture",
                      "source", "svg", "math", "video", "audio", "track", "canvas",
                      "map", "area", "form", "input", "select", "option", "textarea",
                      "link", "meta", "base", "head", "title"})

#: Kept tags that sit inside a word or a sentence; the others (p, br, li, ...)
#: separate words when the text is put on one line (speech_occasion).
_KEPT_INLINE = frozenset({"strong", "b", "em", "i", "sup", "sub"})

#: Unwrapped tags that sit inside a word or a sentence (inline phrasing
#: content): unwrapped as they are. Every other unwrapped tag (div, center,
#: custom elements, ...) gets a space on each side so words never glue.
_INLINE = frozenset({"a", "span", "abbr", "acronym", "cite", "code", "u", "small", "font",
                     "mark", "q", "s", "strike", "time", "var", "kbd", "samp", "dfn",
                     "bdi", "bdo", "data", "ins", "del", "wbr", "tt", "big"})

_CSS = ("body{font-family:Georgia,serif;font-size:11pt;line-height:1.45;margin:2cm}"
        "h1{font-size:16pt}h1+p{color:#444}table{border-collapse:collapse}"
        "td,th{border:1px solid #999;padding:2px 4px}")


class SpeechTextMissing(ValueError):
    """The page holds no speech text under the selector, or too little."""


def is_bis_speech_page(url: str) -> bool:
    """Whether `url` is a BIS speech page (not its PDF): host www.bis.org or
    bis.org, a path under /speeches/ with a slug, not ending in .pdf."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    path = parts.path or ""
    return (parts.scheme.lower() in ("http", "https") and host in _BIS_HOSTS
            and path.startswith("/speeches/") and len(path) > len("/speeches/")
            and not path.lower().endswith(".pdf"))


def is_speech_text_document(data: bytes) -> bool:
    """Whether `data` is a document made by speech_text_document (its marker
    meta in the first 2 KiB)."""
    return bool(_MARKER_RE.search(data[:2048]))


def _clean(node: Tag) -> None:
    """Sanitise `node`'s descendants in place (see the module docstring)."""
    for child in list(node.children):
        if isinstance(child, (Comment, Doctype, ProcessingInstruction, Declaration, CData)):
            child.extract()
        elif isinstance(child, Tag):
            name = (child.name or "").lower()
            if name in _DROPPED:
                child.decompose()
                continue
            _clean(child)
            if name in _KEPT:
                child.attrs = {k: v for k, v in child.attrs.items()
                               if k.lower() in _KEPT_ATTRS and re.fullmatch(r"\d{1,3}", str(v))}
            else:
                # A block-level wrapper must still separate words: unwrap
                # it with a space on each side. An inline one (a, span, ...)
                # is unwrapped as is, so "word<span>s</span>," stays "words,".
                if name not in _INLINE:
                    child.insert_before(NavigableString(" "))
                    child.insert_after(NavigableString(" "))
                child.unwrap()


def _soup(page: bytes) -> BeautifulSoup:
    return BeautifulSoup(page.decode("utf-8", errors="replace"), "lxml")


def speech_occasion(page: bytes, *, selector: str, text_selector: str) -> str:
    """The occasion line of a BIS speech page ("Speech by Ms X, Governor of
    the Bank of Y, at ..., Oslo, 24 September 2026."): the text, on one line,
    of the first match of `selector` that holds any, matches inside the speech
    itself (`text_selector`) left out. "" when the page has none."""
    soup = _soup(page)
    body = soup.select(text_selector)
    for el in soup.select(selector):
        if any(b is el or any(b is up for up in el.parents) for b in body):
            continue
        _clean(el)
        for tag in el.find_all(True):
            if tag.name not in _KEPT_INLINE:
                tag.insert_before(NavigableString(" "))
                tag.insert_after(NavigableString(" "))
        line = " ".join(el.get_text().split())
        if line:
            return line
    return ""


def speech_text_document(page: bytes, *, title: str, date_text: str,
                         selector: str, min_words: int, occasion: str = "",
                         source_url: str = "") -> bytes:
    """The clean document of a BIS speech page (UTF-8 bytes): `title` as
    heading, then, when given, `occasion` (speech_occasion), "Publication
    date given by BIS: <date_text>" (the row's date) and "Source:
    <source_url>", then the sanitised matches of `selector` (a match nested
    inside an earlier one is not repeated).

    Raises SpeechTextMissing when nothing matches `selector` or the matches
    hold fewer than `min_words` words."""
    found = _soup(page).select(selector)
    parts = [p for p in found if not any(q is not p and q in p.parents for q in found)]
    if not parts:
        raise SpeechTextMissing(f"nothing matches {selector!r}")
    fragments: list[str] = []
    words = 0
    for part in parts:
        _clean(part)
        words += len(part.get_text(" ", strip=True).split())
        fragments.append(part.decode_contents())
    if words < min_words:
        raise SpeechTextMissing(f"{words} words under {selector!r}, fewer than {min_words}")
    head = ('<meta charset="utf-8">'
            f"{_MARKER_META}"
            "<meta http-equiv=\"Content-Security-Policy\" "
            "content=\"default-src 'none'; style-src 'unsafe-inline'\">"
            f"<title>{html.escape(title)}</title><style>{_CSS}</style>")
    top = f"<p>{html.escape(occasion, quote=False)}</p>" if occasion else ""
    if date_text:
        # The row's date: the one the page declares (citation_publication_date),
        # else the day in its URL. It is not the day of the speech, and not
        # always right (two stored rows: months before the day in their URL),
        # hence "given by BIS".
        top += f"<p>Publication date given by BIS: {html.escape(date_text)}</p>"
    if source_url:
        top += f"<p>Source: {html.escape(source_url)}</p>"
    doc = (f"<!DOCTYPE html>\n<html><head>{head}</head><body>"
           f"<h1>{html.escape(title, quote=False)}</h1>{top}"
           + "\n".join(fragments) + "</body></html>\n")
    return doc.encode("utf-8")
