"""Fed and RBA year pages: the years come from the bank's own index page.

The adapters used to compute the years from today's date, so on 1 January they
asked for pages the bank had not published yet (`fomchistorical2021.htm`, the
RBA's 2027 pages): a 404 every night, and a quiet night ended degraded (rc 3).

The CLI is run with the nightly's arguments on the real index pages (saved
2026-12-22, tests/fixtures/{fed,rba}); every other page is empty, so the only
thing that can degrade a run is a failed listing. No network.
"""
from __future__ import annotations

import json
from datetime import date

import pytest

import cb_corpus.cli as cli
from cb_corpus.adapters import fed, rba
from cb_corpus.adapters.base import get_adapter
from cb_corpus.http import Fetcher
from cb_corpus.taxonomy import DocType

from .conftest import FIXTURES

FED_INDEX = "https://www.federalreserve.gov/monetarypolicy/fomc_historical_year.htm"
RBA_A1_INDEX = "https://www.rba.gov.au/monetary-policy/int-rate-decisions/"
RBA_A3_INDEX = "https://www.rba.gov.au/monetary-policy/rba-board-minutes/"
INDEXES = {
    FED_INDEX: (FIXTURES / "fed" / "fomc_historical_year.html").read_text(encoding="utf-8"),
    RBA_A1_INDEX: (FIXTURES / "rba" / "int_rate_decisions_index.html").read_text(encoding="utf-8"),
    RBA_A3_INDEX: (FIXTURES / "rba" / "board_minutes_index.html").read_text(encoding="utf-8"),
}
EMPTY = "<html></html>"
#: What the two banks answered 404 for on 2026-12-21.
UNPUBLISHED = ("fomchistorical2021.htm", "/int-rate-decisions/2027/", "/rba-board-minutes/2027/")


class _SecondOfJanuary(date):
    @classmethod
    def today(cls):
        return cls(2027, 1, 2)


class _Site:
    """Both banks on 2 January 2027: `pages` overrides, `down` fails."""

    def __init__(self, pages=None, down=()):
        self.pages = {**INDEXES, **(pages or {})}
        self.down = down
        self.asked: list[str] = []

    def get_text(self, url):
        self.asked.append(url)
        if url in self.down or (url not in self.pages and url.endswith(UNPUBLISHED)):
            raise RuntimeError(f"GET bytes failed (HTTP 404, not retried): {url}")
        return self.pages.get(url, EMPTY)


@pytest.fixture
def nightly(tmp_path, monkeypatch):
    """Run the nightly discover of one bank on `site`; (rc, its source stats)."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(fed, "date", _SecondOfJanuary)
    monkeypatch.setattr(rba, "date", _SecondOfJanuary)

    def run(bank, site):
        monkeypatch.setattr(Fetcher, "get_bytes",
                            lambda self, url: (site.get_text(url).encode(), "text/html"))
        rc = cli.main(["discover", "--banks", bank, "--rounds", "1",
                       "--native-only", "--download"])
        line = (tmp_path / "data" / "runs.jsonl").read_text().splitlines()[-1]
        return rc, json.loads(line)["sources"][0]
    return run


@pytest.mark.parametrize("bank", ["us", "au"])
def test_a_quiet_second_of_january_ends_ok(nightly, bank):
    site = _Site()
    rc, stats = nightly(bank, site)
    assert (rc, stats["fetch_errors"], stats["error_samples"]) == (0, 0, [])
    assert not [u for u in site.asked if u.endswith(UNPUBLISHED)]


@pytest.mark.parametrize("bank,url", [
    ("us", "https://www.federalreserve.gov/monetarypolicy/fomchistorical2020.htm"),
    ("us", "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"),
    ("au", RBA_A1_INDEX + "2026/"),
    ("au", RBA_A3_INDEX + "2026/"),
])
def test_a_listed_page_that_fails_is_still_an_error(nightly, bank, url):
    rc, stats = nightly(bank, _Site(down=(url,)))
    assert rc == 3 and stats["fetch_errors"] >= 1
    assert any(s.endswith(url) for s in stats["error_samples"])


@pytest.mark.parametrize("bank,index", [
    ("us", FED_INDEX), ("au", RBA_A1_INDEX), ("au", RBA_A3_INDEX)])
def test_an_index_that_cannot_be_read_is_an_error(nightly, bank, index):
    rc, stats = nightly(bank, _Site(down=(index,)))
    assert rc == 3 and any(s.endswith(index) for s in stats["error_samples"])


@pytest.mark.parametrize("bank,index", [
    ("us", FED_INDEX), ("au", RBA_A1_INDEX), ("au", RBA_A3_INDEX)])
def test_an_index_that_lists_no_year_is_an_error(nightly, bank, index):
    """A redesign or a block page served with 200 must not read as "no years"."""
    rc, stats = nightly(bank, _Site(pages={index: "<html><p>Moved</p></html>"}))
    assert rc == 3 and any(s.endswith(index) for s in stats["error_samples"])


def test_every_year_walked_before_is_still_walked():
    site = _Site()
    list(get_adapter("us", site)._discover_native(DocType.A2, None))
    assert site.asked == [fed.CAL, FED_INDEX] + [
        fed.HIST.format(year=y) for y in range(1994, 2021)]
    # each RBA index carries the menus of both series: only its own years count
    for doc_type, index, first in ((DocType.A1, RBA_A1_INDEX, 1997),
                                   (DocType.A3, RBA_A3_INDEX, 2006)):
        site = _Site()
        list(get_adapter("au", site)._discover_native(doc_type, None))
        assert site.asked == [index] + [f"{index}{y}/" for y in range(first, 2027)]


def test_since_limits_the_years_walked():
    site = _Site()
    list(get_adapter("us", site)._discover_native(DocType.A3, date(2019, 6, 1)))
    assert site.asked[2:] == [fed.HIST.format(year=y) for y in (2019, 2020)]
    site = _Site()
    list(get_adapter("au", site)._discover_native(DocType.A3, date(2025, 6, 1)))
    assert site.asked[1:] == [f"{RBA_A3_INDEX}{y}/" for y in (2025, 2026)]


def test_a_new_year_is_collected_as_soon_as_the_bank_lists_it():
    fed_2021 = fed.HIST.format(year=2021)
    site = _Site(pages={
        FED_INDEX: INDEXES[FED_INDEX].replace(
            '<li><a href="/monetarypolicy/fomchistorical2020.htm">2020</a></li>',
            '<li><a href="/monetarypolicy/fomchistorical2021.htm">2021</a></li>'
            '<li><a href="/monetarypolicy/fomchistorical2020.htm">2020</a></li>'),
        fed_2021: '<a href="/newsevents/pressreleases/monetary20210127a.htm">s</a>'})
    [rec] = get_adapter("us", site)._discover_native(DocType.A2, None)
    assert (rec.date, rec.source_url) == (date(2021, 1, 27), fed_2021)

    au_2027 = RBA_A3_INDEX + "2027/"
    site = _Site(pages={
        RBA_A3_INDEX: INDEXES[RBA_A3_INDEX].replace(
            '<li><a href="/monetary-policy/rba-board-minutes/2026/">2026</a></li>',
            '<li><a href="/monetary-policy/rba-board-minutes/2027/">2027</a></li>'
            '<li><a href="/monetary-policy/rba-board-minutes/2026/">2026</a></li>'),
        au_2027: '<a href="/monetary-policy/rba-board-minutes/2027/2027-02-02.html">m</a>'})
    [rec] = get_adapter("au", site)._discover_native(DocType.A3, None)
    assert (rec.date, rec.source_url) == (date(2027, 2, 2), au_2027)
