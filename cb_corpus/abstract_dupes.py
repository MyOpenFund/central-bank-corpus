"""TASK-175 (`abstract-pdfs`): rows whose paper the corpus already holds, and
twins inside one plan (spec §5.2).

A row is retired onto another row only when both say it is the same paper:

* `url`: one of the row's URLs (document_url, alt_urls) is an owner's URL
  AND the two agree on the paper number (or, when either has none, on the
  normalised title). Matching is on a key that ignores the scheme and the
  host's case and collapses duplicate slashes: http and https of one Fed
  file are one file. A URL match whose number or title disagrees is NOT a
  duplicate (`url-match-disagrees`): some alt_urls are simply wrong.
* `title`: same bank, same normalised title, SAME number, exactly one
  owner. A different number is never a duplicate: FEDS 2008-30 and 2010-19
  ("Tips from TIPS") are earlier versions of FEDS 2014-24 and keep their own
  rows, point-in-time. Two owners -> `ambiguous-title`.
* `sha` (planner): the chosen PDF's bytes are an existing row's.

An owner is a real PDF row (`storage.is_stampable_owner`: application/pdf,
no html_path), as `replace-artifact retire` requires. Every retire is marked
for review except `sha` and `url` with number agreement.

Twins: two in-scope rows whose chosen PDF is the same (same sha256, or same
original URL). The one whose number the PDF's file name carries wins (then
the earliest date, then the smallest doc_id) and gets `paper`; the others
with the SAME number get `retire duplicate-of:<winner>`, listed after it. A
twin with another number is an earlier version: unresolved
(`twin-different-number:<winner>`), never retired. Same URL but different
bytes (the server changed between two fetches) -> both unresolved.

Title fallback for an owner without a paper number (native sources, e.g.
Banque de France): same bank and title, plus a tie (the owner's source page
is one of the row's URLs, or its file name carries the row's number);
review=True.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlsplit

from .abstract_rules import PaperNumber, Rules, filename_carries, paper_number
from .abstract_types import PlanEntry
from .config import Config
from .paper_check import normalise_tokens
from .storage import is_stampable_owner


@dataclass
class Dup:
    owner: Optional[str] = None
    match: str = ""
    review: bool = False
    reason: Optional[str] = None


def url_key(url: str) -> str:
    if not url or not url.strip():
        return ""
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return url
    path = "/".join(part for part in p.path.split("/") if part != "") or "/"
    return f"{(p.hostname or '').lower()}/{path}" + (f"?{p.query}" if p.query else "")


def _key(n: PaperNumber) -> tuple:
    """Parsed identity of a number: "2002-9" and "2002-09" are one paper."""
    return (n.series, n.year, n.seq, n.suffix)


def _same_number(a: Optional[PaperNumber], b: Optional[PaperNumber]) -> bool:
    return a is not None and b is not None and _key(a) == _key(b)


class DupIndex:
    def __init__(self, rules: Rules):
        self.rules = rules
        self.rows: dict[str, dict] = {}
        self.by_url: dict[str, set[str]] = defaultdict(set)
        self.by_title: dict[tuple[str, str], set[str]] = defaultdict(set)
        self.by_sha: dict[str, set[str]] = defaultdict(set)
        self.stampable: set[str] = set()

    @classmethod
    def from_rows(cls, rows, rules: Rules, cfg: Config) -> "DupIndex":
        idx = cls(rules)
        for row in rows:
            doc_id = row.get("doc_id")
            if not doc_id:
                continue
            idx.rows[doc_id] = row
            if row.get("sha256"):
                idx.by_sha[row["sha256"]].add(doc_id)
            if not is_stampable_owner(row, cfg):
                continue
            idx.stampable.add(doc_id)
            for u in [row.get("document_url") or ""] + list(row.get("alt_urls") or []):
                if u:
                    idx.by_url[url_key(u)].add(doc_id)
            idx.by_title[(idx._scope(row), idx._title(row))].add(doc_id)
        return idx

    def _scope(self, row: dict) -> str:
        return str(row.get("source_code") or "") if self.rules.g("duplicate_scope", "bank") == "bank" else ""

    def _title(self, row: dict) -> str:
        return " ".join(normalise_tokens(str(row.get("title") or ""), self.rules,
                                         keep_stop_words=True))

    def duplicate_of(self, row: dict, number: Optional[PaperNumber]) -> Dup:
        me = row.get("doc_id")
        scope = self._scope(row)
        title = self._title(row)
        owners: list[str] = []
        for u in [row.get("document_url") or ""] + list(row.get("alt_urls") or []):
            if not url_key(u):
                continue
            for o in sorted(self.by_url.get(url_key(u), ())):
                if o != me and o not in owners and self._scope(self.rows[o]) == scope:
                    owners.append(o)
        disagree = False
        for o in owners:
            orow = self.rows[o]
            onum = paper_number(orow, self.rules)
            if number is not None and onum is not None:
                if _same_number(number, onum):
                    return Dup(o, "url", False)
                disagree = True
            elif title and title == self._title(orow):
                return Dup(o, "url", True)
            else:
                disagree = True
        if disagree:
            return Dup(reason="url-match-disagrees")
        if not title:
            return Dup()
        same_title = sorted(o for o in self.by_title.get((scope, title), ()) if o != me)
        matches = []
        for o in same_title:
            orow = self.rows[o]
            onum = paper_number(orow, self.rules)
            if onum is not None:
                if _same_number(number, onum):
                    matches.append(o)
            elif self._linked(row, orow, number):
                matches.append(o)
        if len(matches) > 1:
            return Dup(reason="ambiguous-title")
        if matches:
            return Dup(matches[0], "title", True)
        return Dup()

    def _linked(self, row: dict, owner: dict, number: Optional[PaperNumber]) -> bool:
        """An owner without a paper number (a native-source row) is the same
        paper as a same-title row when something ties them besides the
        title: the owner's source page is one of the row's URLs, or the
        owner's file name carries the row's number."""
        mine = {url_key(u) for u in [row.get("document_url") or ""] + list(row.get("alt_urls") or [])}
        mine.discard("")
        theirs = {url_key(u) for u in [owner.get("source_url") or ""]
                  + list(owner.get("alt_source_urls") or [])}
        if mine & theirs:
            return True
        if number is not None:
            return any(filename_carries(number, u, self.rules)
                       for u in [owner.get("document_url") or ""] + list(owner.get("alt_urls") or [])
                       if u)
        return False

    def sha_owner(self, sha256: str, doc_id: str) -> Optional[str]:
        others = sorted((d not in self.stampable, d) for d in self.by_sha.get(sha256, ())
                        if d != doc_id)
        return others[0][1] if others else None


def resolve_twins(entries: list[PlanEntry], rules: Rules) -> list[PlanEntry]:
    """Entries in plan order, with twins resolved (see the module docstring).
    Non-`paper` entries pass through untouched, in place."""
    papers = [e for e in entries if e.action == "paper"]
    parent = {e.doc_id: e.doc_id for e in papers}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for key in ("sha256", "orig"):
        first: dict[str, str] = {}
        for e in papers:
            k = e.sha256 if key == "sha256" else url_key(str(e.evidence.get("original_url") or e.url))
            if not k:
                continue
            if k in first:
                parent[find(e.doc_id)] = find(first[k])
            else:
                first[k] = e.doc_id
    groups: dict[str, list[PlanEntry]] = defaultdict(list)
    for e in papers:
        groups[find(e.doc_id)].append(e)

    decided: dict[str, list[PlanEntry]] = {}
    for root, members in groups.items():
        if len(members) == 1:
            continue
        if len({m.sha256 for m in members}) > 1:
            for m in members:
                m.action = "unresolved"
                m.candidates = []
                m.evidence["reason"] = "twin-sha-mismatch"
                m.evidence["action"] = "unresolved"
            continue

        def rank(m: PlanEntry):
            url = str(m.evidence.get("original_url") or m.url)
            carries = m.number is not None and filename_carries(m.number, url, rules)
            return (0 if carries else 1, m.date or "9999", m.doc_id)

        members.sort(key=rank)
        winner = members[0]
        retired = []
        for m in members[1:]:
            if not (_same_number(m.number, winner.number)
                    or (m.number is None and winner.number is None)):
                # Two numbers, one file: an earlier version whose own PDF is
                # gone (point-in-time). Never retired onto the later paper.
                m.action = "unresolved"
                m.candidates = []
                m.evidence["reason"] = f"twin-different-number:{winner.doc_id}"
                m.evidence["action"] = "unresolved"
                continue
            m.action = "retire"
            m.candidates = [f"duplicate-of:{winner.doc_id}"]
            m.match = "twin"
            m.review = False
            m.evidence.update(action="retire", match="twin", owner=winner.doc_id, review=False)
            retired.append(m)
        decided[winner.doc_id] = retired

    out: list[PlanEntry] = []
    moved = {m.doc_id for ms in decided.values() for m in ms}
    for e in entries:
        if e.doc_id in moved:
            continue
        out.append(e)
        out.extend(decided.get(e.doc_id, []))
    return out
