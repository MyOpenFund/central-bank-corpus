"""TASK-175: paper numbers per series and file-name matching (abstract_rules)."""
from __future__ import annotations

import pytest

from cb_corpus.abstract_rules import (PaperNumber, filename_carries, is_non_paper, load_rules,
                                      paper_number)

RULES = load_rules()


def _row(source_url: str, document_url: str = "https://example.org/x.html", **extra) -> dict:
    return {"source_url": source_url, "document_url": document_url, **extra}


def _num(series: str, raw: str) -> PaperNumber:
    n = paper_number(_row(f"https://ideas.repec.org/p/x/{series}/{raw}.html"), RULES)
    assert n is not None, raw
    return n


@pytest.mark.parametrize("series,raw,year,seq,suffix", [
    ("fedgfe", "2005-33", 2005, 33, ""),
    ("fedgfe", "96-47", 1996, 47, ""),
    ("fedgfe", "216", None, 216, ""),
    ("fedgfe", "9", None, 9, ""),
    ("fedgif", "1004", None, 1004, ""),
    ("bocawp", "03-34", 2003, 34, ""),
    ("bocawp", "25-31", 2025, 31, ""),
    ("rbardp", "rdp8303", 1983, 3, ""),
    ("rbardp", "rdp8101t", 1981, 1, "t"),
    ("rbardp", "rdp18rev", None, 18, "rev"),
    ("snbwpa", "2007-17", 2007, 17, ""),
    ("banfra", "933", None, 933, ""),
    ("boeewp", "1026", None, 1026, ""),
    ("wpaper", "2641e", None, 2641, "e"),
])
def test_number_from_ideas_source_url(series, raw, year, seq, suffix):
    n = _num(series, raw)
    assert (n.series, n.raw, n.year, n.seq, n.suffix) == (series, raw, year, seq, suffix)


def test_no_ideas_source_url_gives_none():
    ecb = _row("https://www.ecb.europa.eu/foedb/dbs/foedb/publications.en")
    assert paper_number(ecb, RULES) is None


def test_unknown_series_gives_none():
    assert paper_number(_row("https://ideas.repec.org/p/x/unknownser/12.html"), RULES) is None


def test_number_shape_not_in_rules_gives_none():
    assert paper_number(_row("https://ideas.repec.org/p/fip/fedgfe/abc.html"), RULES) is None


def test_filename_anchored():
    nine = PaperNumber("fedgfe", "95-9", 1995, 9, "")
    assert filename_carries(nine, "feds_1995-009.pdf", RULES)
    assert not filename_carries(nine, "feds_1995-019.pdf", RULES)
    assert not filename_carries(nine, "feds_1995-0091.pdf", RULES)
    feds = _num("fedgfe", "2015-75")
    assert filename_carries(feds, "2015075pap.pdf", RULES)
    assert not filename_carries(feds, "2015076pap.pdf", RULES)
    assert filename_carries(_num("fedgfe", "2005-33"), "200533pap.pdf", RULES)


def test_yearless_number_matches_any_year():
    assert filename_carries(_num("fedgfe", "216"), "feds_1992-216.pdf", RULES)
    assert not filename_carries(_num("fedgfe", "216"), "feds_1992-217.pdf", RULES)


def test_filename_other_series():
    assert filename_carries(_num("fedgif", "1004"), "ifdp1004.pdf", RULES)
    ca = _num("bocawp", "03-34")
    assert filename_carries(ca, "wp03-34.pdf", RULES)
    assert filename_carries(ca, "swp2003-34.pdf", RULES)
    assert not filename_carries(ca, "wp03-35.pdf", RULES)
    assert filename_carries(_num("rbardp", "rdp8502"), "rdp8502.pdf", RULES)
    assert filename_carries(_num("snbwpa", "2013-06"), "working_paper_2013_06.n.pdf", RULES)
    assert filename_carries(_num("banfra", "919"), "WP919.pdf", RULES)
    assert filename_carries(_num("wpaper", "2641e"), "dt2641e.pdf", RULES)


def test_filename_ignores_query_and_case():
    ca = _num("bocawp", "06-2")
    assert filename_carries(ca, "WP06-2.PDF", RULES)


@pytest.mark.parametrize("name,expected", [
    ("IFDP1004_TA.pdf", True),
    ("2015055pap_noappendix.pdf", True),
    ("2015055slides.pdf", True),
    ("TechnicalAppendix.pdf", True),
    ("2015055pap.pdf", False),
    ("ifdp1004.pdf", False),
])
def test_non_paper_names(name, expected):
    assert is_non_paper(name, RULES) is expected
