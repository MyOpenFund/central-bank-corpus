"""TASK-175 (`abstract-pdfs`): is a candidate PDF the row's paper? (spec D3)

A candidate is the paper only when ALL of these hold, in this order (the
first failure is the reason returned):

1. it has a PDF's shape (`pdfcheck.check_pdf_bytes`, the rules of every new
   write: magic, `Config.min_pdf_bytes`, `%%EOF`);
2. its file name is not an appendix, slides, data... (`is_non_paper`);
3. it carries the row's paper number: in its file name, or, for a series
   whose rules say `number_in = "first_page"`, in its first page's text;
4. the text of its first `title_pages` pages contains the row's title.

Title rule. Both sides are normalised the same way (NFKC, which folds the
fi/fl/ff ligatures PDFs are full of; accents dropped; `\\"` unescaped;
lowercase; alphanumeric tokens; stop-words and tokens shorter than
`title_min_token_len` dropped, so the "s" of "Canada's" or the "u" of "U.S."
proves nothing). A title of at least `title_min_tokens` distinct tokens
passes when one WINDOW of the text (max(title_window_factor * n, n +
title_window_extra) tokens) holds a share >= `title_min_overlap` of them: the
words must be together, not scattered over two pages. A shorter title
("Output gaps") must appear as a contiguous phrase on the FIRST page. A
title with no token left is `title-unusable`, never a free pass.

A PDF without a text layer, or one pypdf cannot read, is `no-text`: the
number alone never accepts a candidate.
"""
from __future__ import annotations

import io
import re
import unicodedata
from dataclasses import dataclass
from typing import Optional

from .abstract_rules import (PaperNumber, Rules, filename_carries, first_page_regexes,
                             is_non_paper, number_in)
from .config import Config
from .pdfcheck import check_pdf_bytes

_TOKEN = re.compile(r"[a-z0-9]+")
_THOUSANDS = re.compile(r"(\d),(\d{3})\b")


@dataclass
class CheckOpts:
    title_pages: int = 2
    title_min_tokens: int = 4
    title_min_overlap: float = 0.8


@dataclass
class TitleScore:
    ok: bool
    score: float
    mode: str          # "overlap" | "phrase" | "unusable"


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKC", text.replace('\\"', '"'))
    text = "".join(c for c in unicodedata.normalize("NFKD", text)
                   if not unicodedata.combining(c))
    return text.lower()


def normalise_tokens(text: str, rules: Rules, *, keep_stop_words: bool = False) -> list[str]:
    tokens = _TOKEN.findall(_fold(text))
    if keep_stop_words:
        return tokens
    stop = set(rules.g("stop_words", []))
    min_len = int(rules.g("title_min_token_len", 2))
    return [t for t in tokens if t not in stop and len(t) >= min_len]


def pdf_pages(body: bytes, pages: int) -> Optional[list[str]]:
    """Text of each of the first `pages` pages, or None when there is no text
    layer or pypdf cannot read the file (encrypted with a user password,
    broken). An owner-password-only PDF is opened with the empty password
    (AES needs the `cryptography` package)."""
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(body))
        if reader.is_encrypted and not reader.decrypt(""):
            return None
        parts = [(page.extract_text() or "") for page in reader.pages[:max(pages, 1)]]
    except Exception:  # noqa: BLE001 - any unreadable PDF is "no text"
        return None
    return parts if any(p.strip() for p in parts) else None


def pdf_text(body: bytes, pages: int) -> Optional[str]:
    parts = pdf_pages(body, pages)
    return None if parts is None else "\n".join(parts)


def title_in_text(title: str, text: str, rules: Rules, *, min_tokens: int,
                  min_overlap: float) -> TitleScore:
    """Phrase mode (short titles) on `text` as given; overlap mode = the best
    share of the title's distinct tokens inside one window of the text."""
    want = normalise_tokens(title, rules)
    distinct = list(dict.fromkeys(want))
    if not distinct:
        return TitleScore(False, 0.0, "unusable")
    have = normalise_tokens(text, rules)
    if len(distinct) < min_tokens:
        hay = " " + " ".join(have) + " "
        found = (" " + " ".join(want) + " ") in hay
        return TitleScore(found, 1.0 if found else 0.0, "phrase")
    n = len(distinct)
    width = max(int(rules.g("title_window_factor", 2)) * n,
                n + int(rules.g("title_window_extra", 6)))
    wanted = set(distinct)
    best = 0
    for start in range(0, max(len(have) - width, 0) + 1):
        best = max(best, len(wanted.intersection(have[start:start + width])))
        if best == n:
            break
    score = best / n
    return TitleScore(score >= min_overlap, round(score, 3), "overlap")


def check_paper(body: bytes, *, title: str, number: Optional[PaperNumber], url: str,
                rules: Rules, cfg: Config, opts: CheckOpts) -> Optional[str]:
    """None when `body` is the row's paper, else the reason (see the module
    docstring): a `check_pdf_bytes` reason, `non-paper-name`, `no-number`,
    `number-mismatch`, `no-text`, `title-unusable` or `title-mismatch:<score>`."""
    problem = check_pdf_bytes(body, min_bytes=cfg.min_pdf_bytes,
                              require_eof=cfg.pdf_require_eof)
    if problem:
        return problem
    if is_non_paper(url, rules):
        return "non-paper-name"
    if number is None:
        return "no-number"
    mode = number_in(number, rules)
    if mode == "filename" and not filename_carries(number, url, rules):
        return "number-mismatch"
    pages = pdf_pages(body, opts.title_pages)
    if pages is None:
        return "no-text"
    if mode == "first_page":
        first = _THOUSANDS.sub(r"\1\2", _fold(pages[0]))
        if not any(rx.search(first) for rx in first_page_regexes(number, rules)):
            return "number-mismatch"
    short = len(set(normalise_tokens(title, rules))) < opts.title_min_tokens
    text = pages[0] if short else "\n".join(pages)
    score = title_in_text(title, text, rules, min_tokens=opts.title_min_tokens,
                          min_overlap=opts.title_min_overlap)
    if score.mode == "unusable":
        return "title-unusable"
    if not score.ok:
        return f"title-mismatch:{score.score}"
    return None
