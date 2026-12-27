"""TASK-175: duplicate rules (spec §5.2) and twins inside one plan."""
from __future__ import annotations

from cb_corpus.abstract_dupes import DupIndex, resolve_twins
from cb_corpus.abstract_rules import load_rules, paper_number
from cb_corpus.abstract_types import PlanEntry
from cb_corpus.config import Config

RULES = load_rules()
CFG = Config()


def _pdf(doc_id, series, number, title, url, *, bank="us", alt=(), sha=None, html_path=None):
    row = {"doc_id": doc_id, "source_code": bank, "mime_type": "application/pdf",
           "title": title, "document_url": url, "alt_urls": list(alt),
           "source_url": f"https://ideas.repec.org/p/x/{series}/{number}.html" if series else
           "https://www.federalreserve.gov/econres/feds/index.htm",
           "sha256": sha or f"sha-{doc_id}", "year": 2014}
    if html_path:
        row["html_path"] = html_path
    return row


def _html(doc_id, series, number, title, url, *, bank="us", alt=(), year=2010):
    return {"doc_id": doc_id, "source_code": bank, "mime_type": "text/html", "title": title,
            "document_url": url, "alt_urls": list(alt), "year": year,
            "source_url": f"https://ideas.repec.org/p/x/{series}/{number}.html",
            "sha256": f"sha-{doc_id}"}


def _check(index, row):
    return index.duplicate_of(row, paper_number(row, RULES))


FED = "https://www.federalreserve.gov/pubs/feds/"


def test_url_match_needs_number_agreement():
    owner = _pdf("own", "fedgfe", "2005-33", "Term structure", FED + "2005/200533/200533pap.pdf")
    row = _html("h1", "fedgfe", "2005-33", "Term structure", FED + "2005/200533/200533abs.html",
                alt=["http://www.federalreserve.gov/pubs/feds/2005/200533/200533pap.pdf"])
    d = _check(DupIndex.from_rows([owner, row], RULES, CFG), row)
    assert (d.owner, d.match, d.review, d.reason) == ("own", "url", False, None)


def test_url_match_number_written_two_ways():
    owner = _pdf("own", "fedgfe", "2002-09", "Avoiding Nash Inflation", FED + "2002/200209/200209pap.pdf")
    row = _html("h1", "fedgfe", "2002-9", "Avoiding Nash inflation", FED + "2002/200209/200209abs.html",
                alt=[FED + "2002/200209/200209pap.pdf"])
    d = _check(DupIndex.from_rows([owner, row], RULES, CFG), row)
    assert (d.owner, d.match, d.review) == ("own", "url", False)


def test_url_match_with_other_number_disagrees():
    owner = _pdf("own", "fedgfe", "2005-34", "SDR creation and the real-bills doctrine",
                 FED + "x.pdf", alt=["https://alt.example/wrong.pdf"])
    row = _html("h1", "fedgfe", "2005-33", "Growth-led exports: is variety the spice of trade?",
                FED + "y.html", alt=["https://alt.example/wrong.pdf"])
    d = _check(DupIndex.from_rows([owner, row], RULES, CFG), row)
    assert d.owner is None and d.reason == "url-match-disagrees"


def test_url_match_title_decides_when_owner_has_no_number():
    owner = _pdf("own", None, None, "Growth-led exports: is variety the spice of trade?",
                 "https://alt.example/p.pdf")
    row = _html("h1", "fedgfe", "2005-33", "Growth-led exports: is variety the spice of trade?",
                FED + "y.html", alt=["https://alt.example/p.pdf"])
    d = _check(DupIndex.from_rows([owner, row], RULES, CFG), row)
    assert (d.owner, d.match, d.review) == ("own", "url", True)
    other = dict(owner, title="SDR creation and the real-bills doctrine")
    d = _check(DupIndex.from_rows([other, row], RULES, CFG), row)
    assert d.owner is None and d.reason == "url-match-disagrees"


def test_title_match_needs_same_number_tips_from_tips():
    tips = "Tips from TIPS: the informational content of Treasury Inflation-Protected Security prices"
    owner = _pdf("p2014", "fedgfe", "2014-24", tips, FED + "2014/201424/201424pap.pdf")
    h2008 = _html("h2008", "fedgfe", "2008-30", tips, FED + "2008/200830/200830abs.html")
    h2010 = _html("h2010", "fedgfe", "2010-19", tips, FED + "2010/201019/201019abs.html")
    index = DupIndex.from_rows([owner, h2008, h2010], RULES, CFG)
    assert _check(index, h2008).owner is None
    assert _check(index, h2010).owner is None
    same = _html("h2014", "fedgfe", "2014-24", tips, FED + "2014/201424/201424abs.html")
    d = _check(DupIndex.from_rows([owner, same], RULES, CFG), same)
    assert (d.owner, d.match, d.review) == ("p2014", "title", True)


def test_title_two_owners_unresolved():
    t = "Bank capital and the credit crunch"
    a = _pdf("a", "fedgfe", "1993-1", t, FED + "a.pdf")
    b = _pdf("b", "fedgfe", "1993-1", t, FED + "b.pdf")
    row = _html("h", "fedgfe", "1993-1", t, FED + "h.html")
    d = _check(DupIndex.from_rows([a, b, row], RULES, CFG), row)
    assert d.owner is None and d.reason == "ambiguous-title"


def test_owner_must_be_stampable():
    owner = _pdf("own", "fedgfe", "2005-33", "Term structure", FED + "p.pdf",
                 html_path="raw/us/D1/2005/own.html")
    row = _html("h1", "fedgfe", "2005-33", "Term structure", FED + "h.html", alt=[FED + "p.pdf"])
    assert _check(DupIndex.from_rows([owner, row], RULES, CFG), row).owner is None


def test_duplicate_scope_bank():
    owner = _pdf("own", "fedgfe", "2005-33", "Term structure", FED + "p.pdf", bank="ca")
    row = _html("h1", "fedgfe", "2005-33", "Term structure", FED + "h.html")
    assert _check(DupIndex.from_rows([owner, row], RULES, CFG), row).owner is None


def test_sha_owner():
    owner = _pdf("own", "fedgfe", "2005-33", "T", FED + "p.pdf", sha="abc")
    index = DupIndex.from_rows([owner], RULES, CFG)
    assert index.sha_owner("abc", "h1") == "own"
    assert index.sha_owner("abc", "own") is None
    assert index.sha_owner("zzz", "h1") is None


def _paper(doc_id, number, sha, url, date):
    n = paper_number({"source_url": f"https://ideas.repec.org/p/x/fedgfe/{number}.html"}, RULES)
    return PlanEntry(doc_id=doc_id, action="paper", candidates=[f"{url} sha256:{sha}"],
                     sha256=sha, url=url, number=n, date=date,
                     evidence={"original_url": url})


def test_twins_first_gets_paper_others_retire_after():
    url = FED + "2005/200533/200533pap.pdf"
    a = _paper("zz", "2005-33", "S", url, "2005-07-01")     # number matches the file
    b = _paper("aa", "2005-34", "S", url, "2004-01-01")     # earlier, but other number
    other = _paper("mm", "2006-1", "T", FED + "2006/200601/200601pap.pdf", "2006-01-01")
    out = resolve_twins([b, other, a], RULES)
    ids = [(e.doc_id, e.action) for e in out]
    assert ("zz", "paper") in ids
    other_number = next(e for e in out if e.doc_id == "aa")
    assert other_number.action == "unresolved"
    assert other_number.evidence["reason"] == "twin-different-number:zz"
    assert ("mm", "paper") in ids
    same = _paper("ab", "2005-33", "S", url, "2006-01-01")
    out = resolve_twins([a, same], RULES)
    retire = next(e for e in out if e.doc_id == "ab")
    assert retire.candidates == ["duplicate-of:zz"] and retire.match == "twin" and not retire.review


def test_twins_tie_earliest_date_then_doc_id():
    url = "https://www.snb.ch/x/working_paper_2013_06.n.pdf"
    a = _paper("b2", "2013-6", "S", url, "2013-05-01")
    b = _paper("b1", "2013-6", "S", url, "2013-05-01")
    c = _paper("a9", "2013-6", "S", url, "2013-06-01")
    out = resolve_twins([c, a, b], RULES)
    assert [e.doc_id for e in out if e.action == "paper"] == ["b1"]
    assert all(e.review is False for e in out if e.action == "retire")


def test_twins_by_same_url_different_sha_unresolved():
    url = FED + "2005/200533/200533pap.pdf"
    a = _paper("a", "2005-33", "S1", url, "2005-01-01")
    b = _paper("b", "2005-33", "S2", url, "2005-01-01")
    out = resolve_twins([a, b], RULES)
    assert {(e.doc_id, e.action) for e in out} == {("a", "unresolved"), ("b", "unresolved")}
    assert all(e.evidence["reason"] == "twin-sha-mismatch" for e in out)


def test_owner_without_number_linked_by_source_page():
    page = "https://www.banque-france.fr/en/publications/privilege-lost"
    owner = _pdf("own", None, None, "Privilege Lost? The Rise and Fall of a Dominant Global Currency",
                 "https://www.banque-france.fr/system/files/wp932.pdf", bank="fr")
    owner["source_url"] = page
    row = _html("h1", "banfra", "932", "Privilege Lost? The Rise and Fall of a Dominant Global Currency",
                page, bank="fr")
    d = _check(DupIndex.from_rows([owner, row], RULES, CFG), row)
    assert (d.owner, d.match, d.review) == ("own", "title", True)
    unlinked = dict(owner, source_url="https://elsewhere.example/x",
                    document_url="https://www.banque-france.fr/system/files/other.pdf")
    assert _check(DupIndex.from_rows([unlinked, row], RULES, CFG), row).owner is None


def test_owner_without_number_linked_by_file_name():
    owner = _pdf("own", None, None, "Monetary policy and the euro", 
                 "https://publications.banque-france.fr/sites/default/files/medias/documents/dt_639.pdf",
                 bank="fr")
    row = _html("h1", "banfra", "639", "Monetary policy and the euro",
                "https://www.banque-france.fr/sites/default/files/medias/documents/dt_639.pdf", bank="fr")
    d = _check(DupIndex.from_rows([owner, row], RULES, CFG), row)
    assert d.owner == "own" and d.review is True


def test_sha_owner_prefers_real_pdf_owner():
    rendered = _pdf("aaa", "fedgfe", "2005-33", "T", FED + "r.pdf", sha="abc",
                    html_path="raw/us/D1/2005/aaa.html")
    real = _pdf("zzz", "fedgfe", "2005-33", "T", FED + "p.pdf", sha="abc")
    assert DupIndex.from_rows([rendered, real], RULES, CFG).sha_owner("abc", "h") == "zzz"
