"""TASK-175 (`abstract-pdfs`): the per-series rules and the paper number.

The rules live in `abstract_pdfs_rules.toml` beside this module (data, not
code: number shapes, file-name patterns, non-paper words, stop-words, host
families, host rewrites, ...). This module reads them and answers two
questions the planner asks of every row and every candidate PDF:

* `paper_number(row)`: the paper's number in its series, from the row's
  IDEAS `source_url` (`/p/<pub>/<series>/<number>.html`). `repec_handle` is
  missing on most rows, so the URL is the one source.
* `filename_carries(number, name)`: does a PDF file name carry exactly this
  number? Whole-name, case-insensitive match against the series' templates,
  so `9` never matches `19` or `091`. An unknown year (FRASER's year-less
  numbers) matches any 4 digits.
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

RULES_PATH = Path(__file__).with_name("abstract_pdfs_rules.toml")

_IDEAS_PATH = re.compile(r"^/p/[^/]+/(?P<series>[^/]+)/(?P<number>[^/]+)\.html?$", re.I)
_FIELD = re.compile(r"\{(?P<name>yyyy|yy|seq|suffix)(?::0(?P<width>\d))?\}")


@dataclass(frozen=True)
class PaperNumber:
    series: str
    raw: str
    year: Optional[int]
    seq: int
    suffix: str = ""


@dataclass
class SeriesRule:
    number_regex: list[re.Pattern]
    filename_patterns: list[str]
    number_in: str = "filename"
    first_page_patterns: list[str] = field(default_factory=list)


@dataclass
class Rules:
    series: dict[str, SeriesRule]
    globals: dict[str, Any]
    hosts: dict[str, str]
    non_paper: list[re.Pattern]

    def g(self, key: str, default: Any = None) -> Any:
        return self.globals.get(key, default)


def load_rules(path: Optional[Path] = None) -> Rules:
    data = tomllib.loads(Path(path or RULES_PATH).read_text(encoding="utf-8"))
    series: dict[str, SeriesRule] = {}
    for name, spec in (data.get("series") or {}).items():
        number_in = spec.get("number_in", "filename")
        if number_in not in ("filename", "first_page"):
            raise ValueError(f"series {name}: number_in must be filename or first_page")
        series[name] = SeriesRule(
            number_regex=[re.compile(p) for p in spec.get("number_regex", [])],
            filename_patterns=list(spec.get("filename_patterns", [])),
            number_in=number_in,
            first_page_patterns=list(spec.get("first_page_patterns", [])),
        )
    g = dict(data.get("global") or {})
    return Rules(series=series, globals=g, hosts=dict(data.get("hosts") or {}),
                 non_paper=[re.compile(p, re.I) for p in g.get("non_paper_regex", [])])


def _year(match: re.Match, pivot: int) -> Optional[int]:
    gd = match.groupdict()
    if gd.get("yyyy"):
        return int(gd["yyyy"])
    if gd.get("yy"):
        yy = int(gd["yy"])
        return (1900 if yy >= pivot else 2000) + yy
    return None


def paper_number(row: dict, rules: Rules) -> Optional[PaperNumber]:
    """The row's paper number, or None (not an IDEAS source_url, a series the
    rules do not know, or a number of a shape the series does not list)."""
    parts = urlsplit(str(row.get("source_url") or ""))
    if not parts.netloc.lower().endswith("ideas.repec.org"):
        return None
    m = _IDEAS_PATH.match(parts.path)
    if not m:
        return None
    series, raw = m["series"], m["number"]
    rule = rules.series.get(series)
    if rule is None:
        return None
    pivot = int(rules.g("two_digit_year_pivot", 60))
    for rx in rule.number_regex:
        hit = rx.match(raw)
        if hit:
            return PaperNumber(series=series, raw=raw, year=_year(hit, pivot),
                               seq=int(hit["seq"]), suffix=hit.groupdict().get("suffix") or "")
    return None


def _template_regex(template: str, number: PaperNumber) -> str:
    """A regex for `template` filled with `number`; unknown year parts match
    any digits. Literal text is escaped."""
    out: list[str] = []
    pos = 0
    for m in _FIELD.finditer(template):
        out.append(re.escape(template[pos:m.start()]))
        name, width = m["name"], int(m["width"] or 0)
        if name == "yyyy":
            out.append(str(number.year) if number.year else r"\d{4}")
        elif name == "yy":
            out.append(f"{number.year % 100:02d}" if number.year else r"\d{2}")
        elif name == "seq":
            out.append(f"{number.seq:0{width}d}" if width else str(number.seq))
        else:
            out.append(re.escape(number.suffix))
        pos = m.end()
    out.append(re.escape(template[pos:]))
    return "".join(out)


def filename_carries(number: PaperNumber, filename: str, rules: Rules) -> bool:
    """True when the file name (a URL's last path segment, query ignored)
    fully matches one of the series' templates for this number."""
    rule = rules.series.get(number.series)
    if rule is None:
        return False
    name = urlsplit(filename).path.rsplit("/", 1)[-1]
    return any(re.fullmatch(_template_regex(t, number), name, re.I)
               for t in rule.filename_patterns)


def first_page_regexes(number: PaperNumber, rules: Rules) -> list[re.Pattern]:
    """Compiled first-page patterns of the number's series (number_in =
    first_page)."""
    rule = rules.series.get(number.series)
    if rule is None:
        return []
    return [re.compile(_FIELD.sub(lambda m: _field_value(m, number), t), re.I)
            for t in rule.first_page_patterns]


def _field_value(m: re.Match, number: PaperNumber) -> str:
    return _template_regex(m.group(0), number)


def is_non_paper(filename: str, rules: Rules) -> bool:
    """An appendix, slides, data or similar file: never the paper."""
    name = urlsplit(filename).path.rsplit("/", 1)[-1]
    return any(rx.search(name) for rx in rules.non_paper)


def number_in(number: PaperNumber, rules: Rules) -> str:
    rule = rules.series.get(number.series)
    return rule.number_in if rule else "filename"
