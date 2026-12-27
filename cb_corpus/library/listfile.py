"""The list of documents: one compact file made from the public manifests.

The wheel ships it (made by `hatch_build.py`), `update` makes a newer one in the
user's data directory. Standard library only: the build imports this module.
"""
from __future__ import annotations

import calendar
import gzip
import io
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Iterable, Mapping, Optional
from urllib.parse import urlsplit

from ..banks import BIS_63
from ..models import contract_problems
from ..taxonomy import DocType

SCHEMA = 1
FILE_NAME = "documents.jsonl.gz"
SHIPPED = Path(__file__).resolve().parent / FILE_NAME

BANK_CODES = frozenset(b.code for b in BIS_63)
TYPE_CODES = frozenset(t.code for t in DocType)

#: Domains a fallback link may point to: the member banks' own, the names some
#: of them also publish under, and the BIS. A main link is kept wherever it is.
FALLBACK_DOMAINS = frozenset(b.homepage for b in BIS_63) | {
    "bis.org", "riksbank.com", "riksbanken.se", "bank-banque-canada.ca"}

_OLD_BIS = re.compile(r"https?://www\.bis\.org/review/", re.I)
_NEW_BIS_PDF = re.compile(r"https?://www\.bis\.org/speeches/(\d{8})-[^?#]*\.pdf$", re.I)
_BOUND = re.compile(r"([0-9]{4})(?:-([0-9]{2})(?:-([0-9]{2}))?)?")


class ListError(RuntimeError):
    """The list cannot be made, or cannot be read."""


@dataclass(frozen=True)
class Document:
    bank: str
    type: str
    title: str
    url: str                          # the link tried first
    fallback_urls: tuple[str, ...]    # then these, in order
    source_url: str                   # the page it was found on
    date: Optional[date]
    date_precision: str               # day | month | year | unstated, "" when undated
    format: str                       # what `url` should give: pdf | html | another extension
    stored_as_page: bool              # the harvester got a web page: `sha256` is the page's
    doc_id: str
    sha256: str
    provenance: str


@dataclass(frozen=True)
class DocumentList:
    revision: str                     # commit of the public repository
    revision_date: datetime
    documents: tuple[Document, ...]
    origin: str                       # shipped | refreshed


def is_pdf_link(url: str) -> bool:
    return urlsplit(url).path.lower().endswith(".pdf")


def _web_host(url: str) -> str:
    """Host name of an http(s) link, "" for anything else."""
    try:
        parts = urlsplit(url)
        return (parts.hostname or "").lower() if parts.scheme in ("http", "https") else ""
    except ValueError:
        return ""


def _on_a_bank(url: str) -> bool:
    host = _web_host(url)
    return any(host == d or host.endswith("." + d) for d in FALLBACK_DOMAINS)


def _links(row: Mapping, page: bool, day: Optional[date]) -> list[str]:
    """The links of a row, best first (spec 3.2)."""
    main = row["document_url"]
    others = [u for u in dict.fromkeys(row.get("alt_urls") or []) if u != main and _on_a_bank(u)]
    paper = row.get("artifact_url") if row.get("artifact_origin") == "paper" else None
    if isinstance(paper, str) and _web_host(paper) not in ("", "web.archive.org"):
        # The harvester had this row's abstract page, then stored its paper. The
        # link is the paper's address at the bank, even when the copy came from an
        # archive. The page is no document any more: asking for it would only
        # count against the site. alt_urls has the link stored last in front.
        kept = [main] if is_pdf_link(main) else []
        alts = [u for u in row.get("alt_urls") or [] if u == paper or u in others]
        first = [] if paper in alts else [paper]
        return list(dict.fromkeys([*first, *alts, *kept]))
    if _OLD_BIS.match(main):
        # The BIS moved its speeches: the old link now answers with a web page.
        def distance(url: str) -> int:
            try:
                return abs((datetime.strptime(_NEW_BIS_PDF.match(url)[1], "%Y%m%d").date()
                            - (day or date.min)).days)
            except ValueError:
                return sys.maxsize
        first = sorted((u for u in others if _NEW_BIS_PDF.match(u)), key=distance)
    elif page and not is_pdf_link(main):
        first = [u for u in others if is_pdf_link(u)]
    else:
        first = []
    return [*first, main, *(u for u in others if u not in first)]


def document_from_row(row: Mapping) -> Document:
    """One manifest row, as a user sees it. ValueError when it is not one."""
    problems = contract_problems(row)
    if problems:
        raise ValueError("; ".join(problems))
    for key in ("document_url", "doc_id", "doc_type"):
        if not isinstance(row.get(key), str) or not row[key]:
            raise ValueError(f"no `{key}`")
    day = date.fromisoformat(row["date"]) if row.get("date") else None
    mime = (row.get("mime_type") or "").lower()
    page = mime.startswith(("text/html", "application/xhtml")) or bool(row.get("html_path"))
    links = _links(row, page, day)
    if page:
        fmt = "pdf" if is_pdf_link(links[0]) else "html"
    elif mime in ("application/pdf", ""):
        fmt = "pdf"
    else:
        fmt = Path(urlsplit(links[0]).path).suffix.lstrip(".").lower() or "bin"
    return Document(
        bank=row["source_code"], type=row["doc_type"], title=row.get("title") or "",
        url=links[0], fallback_urls=tuple(links[1:]), source_url=row.get("source_url") or "",
        date=day, date_precision=(row.get("date_precision") or "unstated") if day else "",
        format=fmt, stored_as_page=page, doc_id=row["doc_id"], sha256=row.get("sha256") or "",
        provenance=row.get("provenance") or "")


def as_dict(doc: Document) -> dict:
    """JSON-ready form, in the order of the fields."""
    out = dict(vars(doc))
    out["date"] = doc.date.isoformat() if doc.date else None
    out["fallback_urls"] = list(doc.fallback_urls)
    return out


def _from_dict(d: dict) -> Document:
    return Document(**{**d, "fallback_urls": tuple(d["fallback_urls"]),
                       "date": date.fromisoformat(d["date"]) if d["date"] else None})


# -- writing and reading ----------------------------------------------------

def write_list(manifest_files: Mapping[str, bytes], revision: str, revision_date: datetime,
               out: Path) -> int:
    """Make the list from the manifests (file name -> bytes); how many documents.

    All or nothing: a row that cannot be read stops it, and `out` is replaced
    only once the whole file is written. Same input, same bytes."""
    lines: list[str] = []
    seen: set[str] = set()
    for name in sorted(manifest_files):
        for n, raw in enumerate(manifest_files[name].splitlines(), 1):
            if not raw.strip():
                continue
            try:
                row = json.loads(raw)
                if not isinstance(row, dict):
                    raise ValueError("not a row")
                doc = document_from_row(row)
                if doc.doc_id in seen:
                    raise ValueError(f"doc_id {doc.doc_id} is there twice")
            except (ValueError, TypeError, KeyError) as exc:
                raise ListError(f"{name}, line {n}: {exc}") from exc
            seen.add(doc.doc_id)
            lines.append(json.dumps(as_dict(doc), ensure_ascii=False, separators=(",", ":")))
    if not lines:
        raise ListError("no document in the manifests")
    header = {"schema": SCHEMA, "revision": revision,
              "revision_date": revision_date.isoformat(), "count": len(lines)}
    body = "\n".join([json.dumps(header), *lines, ""]).encode("utf-8")
    out.parent.mkdir(parents=True, exist_ok=True)
    part = out.with_name(f"{out.name}.{os.getpid()}.part")
    try:
        # No name and no time in the gzip header: same input, same bytes.
        part.write_bytes(gzip.compress(body, 9, mtime=0))
        os.replace(part, out)
    finally:
        part.unlink(missing_ok=True)
    return len(lines)


def read_list(path: Path, origin: str) -> DocumentList:
    try:
        with gzip.open(path) as fh:
            text = io.TextIOWrapper(fh, encoding="utf-8")
            header = json.loads(text.readline())
            if header.get("schema") != SCHEMA:
                raise ValueError(f"schema {header.get('schema')!r}, this version reads {SCHEMA}")
            when = datetime.fromisoformat(header["revision_date"])
            if when.tzinfo is None:
                raise ValueError("revision date without a time zone")
            docs = tuple(_from_dict(json.loads(line)) for line in text)
        if len(docs) != header["count"]:
            raise ValueError(f"{len(docs)} documents, its header says {header['count']}")
        return DocumentList(header["revision"], when, docs, origin)
    except (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ListError(f"cannot read the list {path}: {exc}") from exc


def data_home() -> Path:
    """Where the refreshed list lives: CB_CORPUS_HOME, else the user's data directory."""
    given = os.environ.get("CB_CORPUS_HOME", "").strip()
    if given:
        return Path(given).expanduser()
    from platformdirs import user_data_path
    return user_data_path("central-bank-corpus", appauthor=False)


def load_list(home: Optional[Path] = None) -> DocumentList:
    """The newer of the shipped list and the refreshed one. No network."""
    found = []
    refreshed = (home or data_home()) / FILE_NAME
    if refreshed.exists():
        try:
            found.append(read_list(refreshed, "refreshed"))
        except ListError as exc:
            print(f"warning: {exc}; ignored", file=sys.stderr)
    if SHIPPED.exists():
        found.append(read_list(SHIPPED, "shipped"))
    if not found:
        raise ListError("no list of documents here (a source checkout has none): "
                        "run `central-bank-corpus update`")
    return max(found, key=lambda lst: lst.revision_date)


# -- selection --------------------------------------------------------------

def period(doc: Document) -> Optional[tuple[date, date]]:
    """First and last day `doc.date` may stand for. A date whose precision is
    not stated is a year when it is a 1 January, a month when it is a 1st: that
    is how the harvester stored them. The BIS index gives real days."""
    d = doc.date
    if d is None:
        return None
    precision = doc.date_precision
    if precision == "unstated":
        precision = "day"
        if d.day == 1 and doc.provenance != "bis_index":
            precision = "year" if d.month == 1 else "month"
    if precision == "year":
        return date(d.year, 1, 1), date(d.year, 12, 31)
    if precision == "month":
        return d.replace(day=1), d.replace(day=calendar.monthrange(d.year, d.month)[1])
    return d, d


def parse_bound(text: str, end: bool) -> date:
    """YYYY, YYYY-MM or YYYY-MM-DD as its first day, or its last when `end`."""
    m = _BOUND.fullmatch(text)
    try:
        if not m:
            raise ValueError
        year, month, day = (int(g) if g else None for g in m.groups())
        if end:
            month = month or 12
            day = day or calendar.monthrange(year, month)[1]
        return date(year, month or 1, day or 1)
    except (ValueError, calendar.IllegalMonthError):
        raise ValueError(f"{text!r} is not a date: YYYY, YYYY-MM or YYYY-MM-DD") from None


def _codes(given: Optional[Iterable[str]], valid: frozenset, what: str, fold) -> Optional[set]:
    if given is None:
        return None
    codes = {fold(c) for c in given}
    unknown = sorted(codes - valid)
    if unknown:
        raise ValueError(f"unknown {what} {', '.join(unknown)}; "
                         f"valid codes: {', '.join(sorted(valid))}")
    return codes


def select(docs: Iterable[Document], banks: Optional[Iterable[str]] = None,
           types: Optional[Iterable[str]] = None, since: Optional[str] = None,
           until: Optional[str] = None) -> tuple[list[Document], int]:
    """The documents asked for, and how many were left out for having no date
    (only when a period is asked for). Both bounds are included."""
    bank_codes = _codes(banks, BANK_CODES, "bank", str.lower)
    type_codes = _codes(types, TYPE_CODES, "type", str.upper)
    first = parse_bound(since, end=False) if since is not None else None
    last = parse_bound(until, end=True) if until is not None else None
    if first and last and first > last:
        raise ValueError(f"since {since} is after until {until}")
    out, undated = [], 0
    for doc in docs:
        if (bank_codes is not None and doc.bank not in bank_codes) or (
                type_codes is not None and doc.type not in type_codes):
            continue
        if first or last:
            span = period(doc)
            if span is None:
                undated += 1
                continue
            if (first and span[1] < first) or (last and span[0] > last):
                continue
        out.append(doc)
    return out, undated
