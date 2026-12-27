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


def _yearless(series, raw, year):
    n = paper_number(_row(f"https://ideas.repec.org/p/x/{series}/{raw}.html", year=year), RULES)
    assert n is not None and n.year is None and n.approx_year == year
    return n


def test_yearless_number_matches_row_year_only():
    n = _yearless("fedgfe", "216", 1992)
    assert filename_carries(n, "feds_1992-216.pdf", RULES)
    assert filename_carries(n, "feds_1993-216.pdf", RULES)          # +- 1 year
    assert not filename_carries(n, "feds_1992-217.pdf", RULES)
    assert not filename_carries(n, "feds_1995-216.pdf", RULES)
    sixty_eight = _yearless("fedgfe", "68", 1989)
    assert not filename_carries(sixty_eight, "199968pap.pdf", RULES)
    assert not filename_carries(sixty_eight, "feds_1995-068.pdf", RULES)


def test_yearless_without_any_year_never_matches_a_year_field():
    n = PaperNumber("fedgfe", "216", None, 216, "")
    assert not filename_carries(n, "feds_1992-216.pdf", RULES)


def test_rba_suffix_is_another_paper():
    t = _num("rbardp", "rdp8101t")
    assert filename_carries(t, "rdp8101t.pdf", RULES)
    assert not filename_carries(t, "rdp8101.pdf", RULES)
    rev = _yearless("rbardp", "rdp27rev", 1973)
    assert filename_carries(rev, "rdp27rev.pdf", RULES)
    assert not filename_carries(rev, "rdp7227.pdf", RULES)
    assert not filename_carries(_yearless("rbardp", "rdp27", 1972), "rdp8027.pdf", RULES)


def test_feds_padding_pairs_never_collide():
    three, thirty = _num("fedgfe", "2005-3"), _num("fedgfe", "2005-30")
    for name in ("200503pap.pdf", "2005003pap.pdf"):
        assert filename_carries(three, name, RULES) and not filename_carries(thirty, name, RULES)
    for name in ("200530pap.pdf", "2005030pap.pdf"):
        assert filename_carries(thirty, name, RULES) and not filename_carries(three, name, RULES)


def test_bdf_working_paper_names():
    n = _num("banfra", "712")
    assert filename_carries(n, "working_paper_712.pdf", RULES)
    assert filename_carries(n, "working-paper-712-2019-03-13_0.pdf", RULES)
    assert not filename_carries(n, "working-paper-7120-2019.pdf", RULES)
    assert filename_carries(_num("banfra", "929"), "WP929_0.pdf", RULES)
    assert not filename_carries(_num("banfra", "929"), "WP9290_0.pdf", RULES)


def test_malformed_urls_and_lookalike_hosts():
    assert paper_number(_row("http://[bad/p/x/fedgfe/2005-33.html"), RULES) is None
    assert paper_number(_row("https://evilideas.repec.org/p/x/fedgfe/2005-33.html"), RULES) is None
    assert not filename_carries(_num("fedgfe", "2005-33"), "http://[bad/200533pap.pdf", RULES)
    assert is_non_paper("http://[bad/x.pdf", RULES)


def test_rules_validation(tmp_path):
    bad = tmp_path / "r.toml"
    bad.write_text('[series.x]\nnumber_regex = ["^(?P<n>\\\\d+)$"]\n')
    with pytest.raises(ValueError, match="seq"):
        load_rules(bad)
    bad.write_text('[series.x]\nnumber_regex = ["^(?P<seq>\\\\d+)$"]\n'
                   'filename_patterns = ["wp{year}.pdf"]\n')
    with pytest.raises(ValueError, match="unknown field"):
        load_rules(bad)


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
    ("annex-b.pdf", True),
    ("wp919-data.pdf", True),
    ("big-data-on-rates.pdf", False),
    ("landslides-and-erratic-markets.pdf", False),
    ("2015055pap.pdf", False),
    ("ifdp1004.pdf", False),
])
def test_non_paper_names(name, expected):
    assert is_non_paper(name, RULES) is expected


def test_every_html_manifest_number_parses_and_no_template_collides():
    """Property check on the committed manifests: every text/html row with an
    IDEAS source_url gets a number, and no file name generated for one row's
    number is accepted for another row's number of the same series."""
    import glob
    import json
    from collections import defaultdict
    from pathlib import Path
    from cb_corpus.abstract_rules import _template_regex
    root = Path(__file__).resolve().parents[1] / "data" / "manifest"
    by_series = defaultdict(list)
    for path in glob.glob(str(root / "*.jsonl")):
        for line in open(path, encoding="utf-8"):
            row = json.loads(line)
            if row.get("mime_type") != "text/html" or "ideas.repec.org" not in row.get("source_url", ""):
                continue
            n = paper_number(row, RULES)
            assert n is not None, row["source_url"]
            by_series[n.series].append(n)
    assert sum(len(v) for v in by_series.values()) > 3000
    for series, numbers in by_series.items():
        names = {}
        for n in set(numbers):
            if n.year is None:
                continue                       # year-less names depend on the row year
            for t in RULES.series[series].filename_patterns:
                name = _template_regex(t, n).replace("\\", "").replace(".*", "x")
                names.setdefault(name.lower(), set()).add(n)
        for name, owners in names.items():
            assert len(owners) == 1, (series, name, owners)
