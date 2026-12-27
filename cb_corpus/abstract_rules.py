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
  so `9` never matches `19` or `091`. A year-less number (FRASER "216", old
  RBA "rdp27") is matched against the row's own year +- `yearless_year_slack`
  (never "any year": FEDS 68 of 1999 and FEDS 68 of 1995 are two papers).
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
_FIELD = re.compile(r"\{(?P<name>yyyy|yy|seq|suffix|\*)(?::0(?P<width>\d))?\}")
_ANY_FIELD = re.compile(r"\{[^}]*\}")
_SPLIT = re.compile(r"[_\-.\s]+")
_DIGIT_ALPHA = re.compile(r"\d+|[a-z]+")


@dataclass(frozen=True)
class PaperNumber:
    series: str
    raw: str
    year: Optional[int]
    seq: int
    suffix: str = ""
    approx_year: Optional[int] = None     # the row's year, for a year-less number


@dataclass
class SeriesRule:
    number_regex: list[re.Pattern]
    filename_patterns: list[str]
    number_in: str = "filename"
    yearless_patterns: list[str] = field(default_factory=list)
    url_forms: list[str] = field(default_factory=list)
    first_page_patterns: list[str] = field(default_factory=list)


@dataclass
class Rules:
    series: dict[str, SeriesRule]
    globals: dict[str, Any]
    hosts: dict[str, str]

    def g(self, key: str, default: Any = None) -> Any:
        return self.globals.get(key, default)


def load_rules(path: Optional[Path] = None) -> Rules:
    data = tomllib.loads(Path(path or RULES_PATH).read_text(encoding="utf-8"))
    series: dict[str, SeriesRule] = {}
    for name, spec in (data.get("series") or {}).items():
        number_in = spec.get("number_in", "filename")
        if number_in not in ("filename", "first_page"):
            raise ValueError(f"series {name}: number_in must be filename or first_page")
        regexes = [re.compile(p) for p in spec.get("number_regex", [])]
        for rx in regexes:
            if "seq" not in rx.groupindex:
                raise ValueError(f"series {name}: number_regex {rx.pattern!r} has no seq group")
        for t in (list(spec.get("filename_patterns", [])) + list(spec.get("first_page_patterns", []))
                  + list(spec.get("yearless_filename_patterns", []))):
            for f in _ANY_FIELD.findall(t):
                if not _FIELD.fullmatch(f) and not re.fullmatch(r"\{\d+(,\d*)?\}", f):
                    raise ValueError(f"series {name}: unknown field {f} in {t!r}")
        series[name] = SeriesRule(
            number_regex=regexes,
            filename_patterns=list(spec.get("filename_patterns", [])),
            number_in=number_in,
            first_page_patterns=list(spec.get("first_page_patterns", [])),
            yearless_patterns=list(spec.get("yearless_filename_patterns", [])),
            url_forms=list(spec.get("url_forms", [])),
        )
    g = dict(data.get("global") or {})
    return Rules(series=series, globals=g, hosts=dict(data.get("hosts") or {}))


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
    try:
        parts = urlsplit(str(row.get("source_url") or ""))
    except ValueError:
        return None
    if parts.netloc.lower() not in ("ideas.repec.org", "www.ideas.repec.org"):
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
            year = _year(hit, pivot)
            approx = None
            if year is None:
                try:
                    approx = int(row.get("year") or str(row.get("date") or "")[:4])
                except ValueError:
                    approx = None
            return PaperNumber(series=series, raw=raw, year=year, seq=int(hit["seq"]),
                               suffix=hit.groupdict().get("suffix") or "", approx_year=approx)
    return None


def _years(number: PaperNumber, slack: int) -> list[int]:
    if number.year:
        return [number.year]
    if number.approx_year:
        return list(range(number.approx_year - slack, number.approx_year + slack + 1))
    return []


def _template_regex(template: str, number: PaperNumber, slack: int = 1) -> str:
    """A regex for `template` filled with `number`. A year-less number's year
    is the row year +- `slack`; with no year at all a year field never matches.
    `{*}` is any text. Literal text is escaped."""
    out: list[str] = []
    pos = 0
    years = _years(number, slack)
    never = r"(?!x)x"
    for m in _FIELD.finditer(template):
        out.append(re.escape(template[pos:m.start()]))
        name, width = m["name"], int(m["width"] or 0)
        if name == "yyyy":
            out.append("(?:" + "|".join(str(y) for y in years) + ")" if years else never)
        elif name == "yy":
            out.append("(?:" + "|".join(f"{y % 100:02d}" for y in years) + ")" if years else never)
        elif name == "*":
            out.append(".*")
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
    name = _basename(filename)
    if name is None:
        return False
    slack = int(rules.g("yearless_year_slack", 1))
    templates = rule.filename_patterns + (rule.yearless_patterns if number.year is None else [])
    return any(re.fullmatch(_template_regex(t, number, slack), name, re.I) for t in templates)


def _basename(url: str) -> Optional[str]:
    try:
        return urlsplit(url).path.rsplit("/", 1)[-1]
    except ValueError:
        return None


def first_page_regexes(number: PaperNumber, rules: Rules) -> list[re.Pattern]:
    """Compiled first-page patterns of the number's series (number_in =
    first_page)."""
    rule = rules.series.get(number.series)
    if rule is None:
        return []
    slack = int(rules.g("yearless_year_slack", 1))
    return [re.compile(_FIELD.sub(lambda m: _template_regex(m.group(0), number, slack), t), re.I)
            for t in rule.first_page_patterns]


def is_non_paper(filename: str, rules: Rules) -> bool:
    """An appendix, slides, data or similar file: never the paper. Judged on
    the name's tokens (split on _ - . spaces and digit/letter boundaries:
    "2015055slides" is 2015055 + slides), so a slug that merely
    contains a word ("big-data-on-rates", "landslides") is not caught; a
    malformed URL counts as non-paper."""
    name = _basename(filename)
    if name is None:
        return True
    low = name.lower()
    stem = low[:-4] if low.endswith(".pdf") else low
    tokens = [t for part in _SPLIT.split(stem) for t in _DIGIT_ALPHA.findall(part)]
    if any(t in set(rules.g("non_paper_tokens", [])) for t in tokens):
        return True
    if tokens and tokens[-1] in set(rules.g("non_paper_last_tokens", [])):
        return True
    return any(sub in low for sub in rules.g("non_paper_substrings", []))


def number_in(number: PaperNumber, rules: Rules) -> str:
    rule = rules.series.get(number.series)
    return rule.number_in if rule else "filename"


def expand_url_forms(number: PaperNumber, rules: Rules) -> list[str]:
    """The series' `url_forms` filled with the number. The year is the
    number's own, else the row's (no slack: these are Wayback lookups of
    one URL each); a form needing a year is skipped when there is none."""
    rule = rules.series.get(number.series)
    if rule is None:
        return []
    year = number.year or number.approx_year
    out: list[str] = []
    for t in rule.url_forms:
        def fill(m: re.Match) -> str:
            name, width = m["name"], int(m["width"] or 0)
            if name == "yyyy":
                return str(year)
            if name == "yy":
                return f"{year % 100:02d}"
            if name == "seq":
                return f"{number.seq:0{width}d}" if width else str(number.seq)
            return number.suffix if name == "suffix" else ""
        if year is None and ("{yyyy}" in t or "{yy}" in t):
            continue
        out.append(_FIELD.sub(fill, t))
    return out


def host_family(url: str, rules: Rules) -> Optional[str]:
    """The host family of a URL from [hosts] (longest matching suffix)."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return None
    best = None
    for suffix, family in rules.hosts.items():
        if host == suffix or host.endswith("." + suffix):
            if best is None or len(suffix) > len(best[0]):
                best = (suffix, family)
    return best[1] if best else None


def rewrite_host(url: str, rules: Rules) -> str:
    """Apply [global].host_rewrites (e.g. previsualizacion.bde.es -> www.bde.es)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    new = (rules.g("host_rewrites", {}) or {}).get((parts.hostname or "").lower())
    return parts._replace(netloc=new).geturl() if new else url
