"""TASK-72 (reviews 12-03 C1/C2, 12-21 I4/I5; Marc 2026-12-22: option B plus
the BIS failure-share rule for every source).

B: a native bank/type whose EVERY listing request fails is a failed walk
(recorded, truncated: the run ends rc 3 even when other banks found new
documents); some failed requests among successful ones are only logged.
Share rule: more than Config.source_max_failed_fraction of a bank's downloads
failing, and at least Config.source_min_failed of them, ends the run rc 3
even with new documents.
"""
from __future__ import annotations

from datetime import date

import pytest

from cb_corpus import pipeline
from cb_corpus.adapters.base import get_adapter
from cb_corpus.adapters.listing_crawler import ListingCrawlerAdapter
from cb_corpus.banks import get_bank
from cb_corpus.config import Config
from cb_corpus.http import Fetcher
from cb_corpus.runreport import RunReport
from cb_corpus.sources import boj_wp
from cb_corpus.taxonomy import DocType

SILENT_SIX = ["jp", "de", "fr", "se", "ca", "ch"]


def _block_everything(monkeypatch):
    def refuse(self, url, *a, **k):
        raise RuntimeError(f"HTTP 403 for {url}")
    monkeypatch.setattr(Fetcher, "get_text", refuse)
    monkeypatch.setattr(Fetcher, "get_bytes", refuse)


def _run(tmp_path, codes, **cfg_kw):
    report = RunReport("central-bank-corpus", "discover")
    scope = tuple(dict.fromkeys(t for c in codes for t in get_adapter(c).native_types))
    pipeline.run(bank_codes=codes, scope=scope, dry_run=True, native_only=True,
                 config=Config(data_dir=tmp_path, **cfg_kw), report=report)
    return report


# ---- B: every listing request fails ------------------------------------

@pytest.mark.parametrize("code", SILENT_SIX)
def test_a_fully_blocked_native_bank_ends_degraded(tmp_path, monkeypatch, code):
    _block_everything(monkeypatch)
    report = _run(tmp_path, [code])
    src = report.source(code)
    assert src.truncated, src.to_dict()
    assert any("every listing request failed" in s for s in src.error_samples)
    assert report.finish() == 3


def test_blocked_bank_is_not_hidden_by_another_banks_new_documents(tmp_path, monkeypatch):
    _block_everything(monkeypatch)
    report = _run(tmp_path, ["de"])
    report.source("us").docs_new = 7          # another bank had a good night
    assert report.finish() == 3


# ---- B: one request among several fails ---------------------------------

def _crawler(fetcher, urls):
    return ListingCrawlerAdapter(get_bank("ca"), fetcher,
                                 entries={DocType.A1: [(u, r"\.pdf$") for u in urls]})


class _Fetcher:
    def __init__(self, fail):
        self.fail, self.calls = set(fail), []

    def get_text(self, url):
        self.calls.append(url)
        if url in self.fail:
            raise RuntimeError("HTTP 404")
        return "<html><a href='/x/2026-03-04-a.pdf'>A</a></html>"


def test_one_failed_listing_among_good_ones_is_logged_not_recorded(capsys):
    f = _Fetcher(fail={"https://ex.test/b"})
    ad = _crawler(f, ["https://ex.test/a", "https://ex.test/b"])
    list(ad.discover(DocType.A1))
    assert len(f.calls) == 2
    assert ad.errors == []
    assert "1 of 2 listing request(s) failed" in capsys.readouterr().err


def test_all_listings_failed_is_recorded_once_as_blocked():
    f = _Fetcher(fail={"https://ex.test/a", "https://ex.test/b"})
    ad = _crawler(f, ["https://ex.test/a", "https://ex.test/b"])
    list(ad.discover(DocType.A1))
    (err,) = ad.errors
    assert err["blocked"] is True and err["bank"] == "ca"
    assert "every listing request failed (2 of 2)" in err["error"]


def test_the_tally_is_removed_after_the_walk():
    f = _Fetcher(fail=set())
    ad = _crawler(f, ["https://ex.test/a"])
    list(ad.discover(DocType.A1))
    assert ad.fetcher is f


def test_boj_bounded_sync_in_january_also_asks_last_year(monkeypatch):
    """A night in January only needs this year's page, which BoJ has not
    published yet (404): asking last year's page too means a 404 there is
    one failure among two requests, not a blocked bank."""
    class D(date):
        @classmethod
        def today(cls):
            return date(2027, 1, 20)
    monkeypatch.setattr(boj_wp, "date", D)
    asked = []

    class F:
        def get_text(self, url):
            asked.append(url)
            if "2027" in url:
                raise RuntimeError("HTTP 404")
            return "<html></html>"
    list(boj_wp.discover_boj_wp(F(), since=date(2027, 1, 13)))
    assert any("2027" in u for u in asked) and any("2026" in u for u in asked)


# ---- the share rule for every source ------------------------------------

def _share(tmp_path, error, saved, **cfg_kw):
    report = RunReport("central-bank-corpus", "discover")
    cfg = Config(data_dir=tmp_path, **cfg_kw)
    counts = {"saved": saved, "error": error}
    report.source("gb").record_saved_counts(counts)
    pipeline.judge_failure_share("gb", counts, cfg, report)
    return report.finish()


def test_share_just_below_the_threshold_stays_ok(tmp_path):
    # 5 of 25 = 20 %: not MORE than 20 %
    assert _share(tmp_path, error=5, saved=20) == 0


def test_share_just_above_the_threshold_degrades(tmp_path):
    # 6 of 26 = 23 %
    assert _share(tmp_path, error=6, saved=20) == 3


def test_share_below_the_floor_stays_ok(tmp_path):
    # 4 of 5 = 80 % but only 4 failures (< 5)
    assert _share(tmp_path, error=4, saved=1) == 0


def test_one_new_document_no_longer_hides_forty_failures(tmp_path):
    assert _share(tmp_path, error=40, saved=1) == 3


def test_share_threshold_is_a_setting(tmp_path):
    assert _share(tmp_path, error=6, saved=20, source_max_failed_fraction=0.5) == 0
    assert _share(tmp_path, error=4, saved=1, source_min_failed=3) == 3


def test_share_rule_reaches_the_run_through_discover(tmp_path, monkeypatch):
    calls = []

    def judge(code, counts, cfg, report):
        calls.append(code)
    monkeypatch.setattr(pipeline, "judge_failure_share", judge)
    _block_everything(monkeypatch)
    _run(tmp_path, ["de"])
    assert calls == ["de"]


def test_share_settings_are_validated():
    c = Config()
    assert c.source_max_failed_fraction == 0.2 and c.source_min_failed == 5
    for bad in (0, 1.5, True):
        with pytest.raises(ValueError):
            Config(source_max_failed_fraction=bad)
    for bad in (0, -1, True, 2.5):
        with pytest.raises(ValueError):
            Config(source_min_failed=bad)
