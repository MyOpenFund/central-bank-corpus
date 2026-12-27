"""Download documents of the list into a folder of the user's.

    <folder>/index.jsonl                                      one line per saved document
    <folder>/<bank>/<type>/<year>/<date>_<title>_<doc_id>.pdf

Running the same request again skips what is there and tries the rest. One run
at a time per folder.
"""
from __future__ import annotations

import json
import os
import re
import sys
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional
from urllib.parse import urlsplit

from ..pdfcheck import EOF_WINDOW, MAGIC_WINDOW, has_pdf_magic, pdf_problem
from .listfile import Document, as_dict, is_pdf_link, period
from .polite import (Answer, FetchFailed, Gone, HostStopped, Politeness, PoliteClient,
                     host_name)

INDEX = "index.jsonl"
MIN_PDF_BYTES = 1024
_TITLE_CHARS = 60
_SECTION_NAMES = frozenset({"", "index", "default", "home"})
_ERROR_NAMES = frozenset({"error", "404", "notfound", "not-found", "pagenotfound",
                          "page-not-found"})
_PACKAGE = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Result:
    document: Document
    status: str                  # saved | present | gone | failed | not-tried
    reason: str = ""
    file: Optional[Path] = None


def stated_date(doc: Document) -> str:
    """The date as precisely as it is known: a name never gives a day nobody stated."""
    span = period(doc)
    if span is None:
        return "undated"
    first, last = span
    if first == last:
        return first.isoformat()
    return first.isoformat()[:4 if last.month != first.month else 7]


def file_name(doc: Document, ext: str) -> str:
    """Path of a document under the folder: plain ASCII, valid on every system."""
    # U+2019 has no ASCII form: without this, "l’été" would read "lete".
    plain = unicodedata.normalize("NFKD", doc.title.replace("\u2019", " "))
    plain = plain.encode("ascii", "ignore").decode()
    title = re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")[:_TITLE_CHARS].strip("-")
    parts = [stated_date(doc), title, doc.doc_id]
    year = str(doc.date.year) if doc.date else "undated"
    return f"{doc.bank}/{doc.type}/{year}/{'_'.join(p for p in parts if p)}.{ext}"


def minimum_seconds(documents: Iterable[Document], politeness: Politeness) -> float:
    """Time the delays alone take, one request per document after each host's
    robots.txt. Redirects, second links, a site's own longer delay add to it."""
    hosts = Counter(host_name(d.url) for d in documents)
    return sum(hosts.values()) * politeness.delay_seconds


# -- the folder -------------------------------------------------------------

class _Folder:
    def __init__(self, to: Path):
        self.root = Path(to).expanduser().resolve()
        if self.root == _PACKAGE or _PACKAGE in self.root.parents:
            raise ValueError(f"{self.root} is inside the installed package: choose a folder of yours")
        self.root.mkdir(parents=True, exist_ok=True)
        self.index = self.root / INDEX
        self._held: dict[str, tuple[str, int]] = {}
        self._newline_first = False
        self._read()

    def _read(self) -> None:
        if not self.index.exists():
            return
        data = self.index.read_bytes()
        self._newline_first = bool(data) and not data.endswith(b"\n")
        for n, raw in enumerate(data.split(b"\n"), 1):
            if not raw.strip():
                continue
            try:
                line = json.loads(raw)
                entry = (line["doc_id"], line["file"], line["bytes"])
                if [type(v) for v in entry] != [str, str, int]:
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                print(f"warning: {self.index}, line {n} cannot be read: its document "
                      "is downloaded again if asked for", file=sys.stderr)
                continue
            self._held[entry[0]] = entry[1:]

    def held(self, doc: Document) -> Optional[Path]:
        """The file of `doc` when it is there with the size recorded."""
        name, size = self._held.get(doc.doc_id, ("", -1))
        if not name:
            return None
        path = (self.root / name).resolve()
        if self.root not in path.parents or not path.is_file() or path.stat().st_size != size:
            return None
        return path

    def part(self, doc: Document) -> Path:
        path = self.root / file_name(doc, "x")
        path.parent.mkdir(parents=True, exist_ok=True)
        return path.with_name(f".{doc.doc_id}.part")

    def add(self, doc: Document, answer: Answer, got: str) -> Path:
        """The file first, its line after: an accident between the two only
        costs one more download."""
        name = file_name(doc, got)
        path = self.root / name
        os.replace(answer.path, path)
        same = None if doc.stored_as_page or not doc.sha256 else answer.sha256 == doc.sha256
        line = {**as_dict(doc), "sha256": answer.sha256, "file": name, "got": got,
                "bytes": answer.size, "url_used": answer.url,
                "redirected": answer.moved, "same_as_listed": same,
                "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        text = json.dumps(line, ensure_ascii=False) + "\n"
        with self.index.open("ab") as fh:
            fh.write(("\n" if self._newline_first else "").encode() + text.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        self._newline_first = False
        self._held[doc.doc_id] = (name, answer.size)
        return path


def _folder_and_name(url: str) -> tuple[str, str]:
    """("/a/b/", "c") for /a/b/c.en.html; no name for /a/b/ or /a/b/index.html."""
    folder, _, name = urlsplit(url).path.lower().rpartition("/")
    name = name.split(".", 1)[0]
    return folder + "/", "" if name in _SECTION_NAMES else name


def _lost(asked: str, url: str) -> bool:
    """A moved link that ends on a home, section or error page: sites do that
    with pages they removed. Many documents have a section's link themselves
    (/mpr-2013-01/, /587/default.htm): those may move to another such link, only
    not to a folder above."""
    folder, name = _folder_and_name(url)
    if name:
        return name in _ERROR_NAMES
    asked_folder, asked_name = _folder_and_name(asked)
    if folder == "/":
        return True
    if asked_name:
        return folder.rstrip("/").rpartition("/")[2] != asked_name
    return asked_folder != folder and asked_folder.startswith(folder)


# -- one document -----------------------------------------------------------

def _check(doc: Document, answer: Answer) -> tuple[str, str]:
    """(type obtained, "") or ("", what is wrong). An answer 200 is not a document."""
    with answer.path.open("rb") as fh:
        head = fh.read(65536)
        fh.seek(max(0, answer.size - EOF_WINDOW))
        tail = fh.read()
    if has_pdf_magic(head[:MAGIC_WINDOW]):
        problem = pdf_problem(head, tail, answer.size, min_bytes=MIN_PDF_BYTES, require_eof=True)
        return ("", f"damaged PDF ({problem})") if problem else ("pdf", "")
    html = (answer.mime in ("text/html", "application/xhtml+xml")
            or head.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html")))
    if html:
        if doc.stored_as_page and not is_pdf_link(answer.asked):
            if answer.moved and _lost(answer.asked, answer.url):
                return "", f"no longer there, the site sends to {answer.url}"
            return ("html", "") if head.strip() else ("", "empty page")
        return "", f"a web page, not the document: {answer.url}"
    if doc.format not in ("pdf", "html") and answer.size:
        return doc.format, ""
    return "", f"not a {doc.format} ({answer.mime or 'no type'}, {answer.size} bytes)"


def _one(doc: Document, folder: _Folder, client: PoliteClient) -> Result:
    held = folder.held(doc)
    if held:
        return Result(doc, "present", file=held)
    part = folder.part(doc)
    reasons, kinds = [], set()
    try:
        for url in (doc.url, *doc.fallback_urls):
            try:
                answer = client.get(url, part)
                got, problem = _check(doc, answer)
                client.judge(answer, good=not problem)
                if not problem:
                    note = f"the site sent to {answer.url}" if answer.moved else ""
                    return Result(doc, "saved", note, folder.add(doc, answer, got))
                kinds.add("failed")
            except HostStopped as exc:
                kinds.add("not-tried")
                problem = f"host left alone, {exc}"
            except Gone as exc:
                kinds.add("gone")
                problem = str(exc)
            except FetchFailed as exc:
                kinds.add("failed")
                problem = str(exc)
            reasons.append(f"{url}: {problem}")
    finally:
        part.unlink(missing_ok=True)
    status = next(s for s in ("failed", "not-tried", "gone") if s in kinds)
    return Result(doc, status, "; ".join(reasons))


def download(documents: Iterable[Document], to: Path | str,
             politeness: Politeness = Politeness(), client: Optional[PoliteClient] = None,
             on_result: Optional[Callable[[Result], None]] = None) -> list[Result]:
    """Download `documents` into the folder `to`, one request at a time.

    What is already there is not asked for again. A document that cannot be had
    is a Result with its reason, never an exception; a full disk or a folder
    that cannot be written stops the run (OSError)."""
    folder = _Folder(Path(to))
    client = client or PoliteClient(politeness)
    results = []
    for doc in documents:
        result = _one(doc, folder, client)
        results.append(result)
        if on_result:
            on_result(result)
    return results
