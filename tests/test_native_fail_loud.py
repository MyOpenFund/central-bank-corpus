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

@pytest.fixture(autouse=True)
def _no_threshold_env(monkeypatch):
    monkeypatch.delenv("CB_SOURCE_MAX_FAILED_FRACTION", raising=False)
    monkeypatch.delenv("CB_SOURCE_MIN_FAILED", raising=False)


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


def _fake_saves(monkeypatch, rounds):
    """Storage.save_many returns these counts, one dict per call (round)."""
    from cb_corpus.storage import Storage
    seq = iter(rounds)
    # every listing answers an empty page: no network, no failure
    monkeypatch.setattr(Fetcher, "get_text", lambda self, url, *a, **k: "<html></html>")

    def save_many(self, recs, **k):
        list(recs)                     # the walk runs, as in a real save
        return dict(next(seq, {}))
    monkeypatch.setattr(Storage, "save_many", save_many)


def test_real_counts_degrade_a_discover_run(tmp_path, monkeypatch):
    _fake_saves(monkeypatch, [{"saved": 1, "error": 40}])
    report = RunReport("central-bank-corpus", "discover")
    pipeline.run(bank_codes=["de"], scope=(DocType.D1,), dry_run=False, native_only=True,
                 config=Config(data_dir=tmp_path), report=report)
    assert report.finish() == 3
    assert any("40 of 41 downloads failed" in w for w in report.to_dict()["warnings"])


def test_a_failure_a_later_round_recovers_does_not_degrade(tmp_path, monkeypatch):
    _fake_saves(monkeypatch, [{"saved": 20, "error": 6}, {"saved": 6}, {}])
    report = RunReport("central-bank-corpus", "discover")
    pipeline.run(bank_codes=["de"], scope=(DocType.D1,), dry_run=False, native_only=True,
                 max_rounds=3, config=Config(data_dir=tmp_path), report=report)
    assert report.finish() == 0


def test_a_blocked_walk_a_later_round_recovers_does_not_truncate(tmp_path, monkeypatch):
    from cb_corpus.adapters.base import BankAdapter
    state = {"n": 0}

    def walk(self, doc_type, since):
        state["n"] += 1
        if state["n"] == 1:
            self.errors.append({"bank": self.bank.code, "context": "D1 listing",
                                "error": "Blocked: every listing request failed (1 of 1)",
                                "blocked": True})
        return iter(())
    monkeypatch.setattr(BankAdapter, "_walk_native", walk)
    _fake_saves(monkeypatch, [{}, {}, {}])
    report = RunReport("central-bank-corpus", "discover")
    pipeline.run(bank_codes=["de"], scope=(DocType.D1,), dry_run=False, native_only=True,
                 max_rounds=3, config=Config(data_dir=tmp_path), report=report)
    assert state["n"] == 2 and not report.source("de").truncated


def test_blocked_sample_comes_first(tmp_path, monkeypatch):
    from cb_corpus.adapters.base import BankAdapter

    def walk(self, doc_type, since):
        for i in range(6):
            self.errors.append({"bank": "de", "context": "x", "error": f"HTTP 500 #{i}"})
        self.errors.append({"bank": "de", "context": "D1 listing", "blocked": True,
                            "error": "Blocked: every listing request failed (7 of 7)"})
        return iter(())
    monkeypatch.setattr(BankAdapter, "_walk_native", walk)
    report = _run(tmp_path, ["de"])
    src = report.source("de")
    assert "Blocked" in src.error_samples[0] and src.truncated


def test_share_rule_on_a_repec_series(tmp_path, monkeypatch):
    from cb_corpus.sources.repec import SERIES
    code = next(iter(SERIES))
    _fake_saves(monkeypatch, [{"saved": 2, "error": 30}])
    report = RunReport("central-bank-corpus", "repec")
    pipeline.run_repec(bank_codes=[code], dry_run=False, config=Config(data_dir=tmp_path),
                       report=report)
    assert report.finish() == 3
    assert any(w.startswith(f"repec:{code}:") for w in report.to_dict()["warnings"])


def test_thresholds_from_the_environment(monkeypatch, capsys):
    monkeypatch.setenv("CB_SOURCE_MAX_FAILED_FRACTION", "0.5")
    monkeypatch.setenv("CB_SOURCE_MIN_FAILED", "3")
    c = Config()
    assert c.source_max_failed_fraction == 0.5 and c.source_min_failed == 3
    monkeypatch.setenv("CB_SOURCE_MAX_FAILED_FRACTION", "1.5")
    monkeypatch.setenv("CB_SOURCE_MIN_FAILED", "zero")
    c = Config()
    assert c.source_max_failed_fraction == 0.2 and c.source_min_failed == 5
    err = capsys.readouterr().err
    assert "CB_SOURCE_MAX_FAILED_FRACTION" in err and "CB_SOURCE_MIN_FAILED" in err


def test_share_settings_are_validated():
    c = Config()
    assert c.source_max_failed_fraction == 0.2 and c.source_min_failed == 5
    for bad in (0, 1.5, True):
        with pytest.raises(ValueError):
            Config(source_max_failed_fraction=bad)
    for bad in (0, -1, True, 2.5):
        with pytest.raises(ValueError):
            Config(source_min_failed=bad)


# ---- quarantined retries are left out of the share (Marc 2026-12-22) ---

def _quarantined_storage(tmp_path, monkeypatch, dead, alive_ok=0, alive_dead=0):
    """A Storage on the Sunday sweep (QUARANTINE_RETRY=1) whose `dead` URLs
    are already quarantined (seeded) and fail again; plus `alive_ok` new URLs
    that save and `alive_dead` new URLs that fail for the first time."""
    from cb_corpus.models import DocRecord
    from cb_corpus.storage import Storage
    from tests.conftest import pdf_body
    monkeypatch.setenv("QUARANTINE_RETRY", "1")
    st = Storage(Config(data_dir=tmp_path))
    recs = []
    for i in range(dead):
        url = f"https://ex.test/dead{i}.pdf"
        st.quarantine.seed(url, "test")
        recs.append(url)
    recs += [f"https://ex.test/ok{i}.pdf" for i in range(alive_ok)]
    recs += [f"https://ex.test/new-dead{i}.pdf" for i in range(alive_dead)]

    def get_bytes(url):
        if "ok" in url:
            return pdf_body(f"%PDF-1.4 {url}".encode()), "application/pdf"
        raise RuntimeError("HTTP 404")
    st.fetcher.get_bytes = get_bytes
    records = [DocRecord(bank_code="gb", doc_type=DocType.D1, title=u, document_url=u,
                         date=date(2026, 12, 20), mime_type="application/pdf") for u in recs]
    return st, records


def test_quarantined_retries_are_counted_apart(tmp_path, monkeypatch):
    st, recs = _quarantined_storage(tmp_path, monkeypatch, dead=3, alive_ok=2, alive_dead=1)
    counts = st.save_many(recs)
    assert counts["error"] == 4 and counts["error-quarantined"] == 3
    assert counts["saved"] == 2
    report = RunReport("central-bank-corpus", "repec")
    report.source("gb").record_saved_counts(counts)
    assert report.source("gb").docs_seen == 6          # the sub-count is not a 7th record


def test_no_retry_bypass_means_no_quarantined_failures(tmp_path, monkeypatch):
    st, recs = _quarantined_storage(tmp_path, monkeypatch, dead=3, alive_ok=1)
    monkeypatch.delenv("QUARANTINE_RETRY")              # a weekday: skipped, not retried
    counts = st.save_many(recs)
    assert counts.get("skip", 0) == 3 and "error-quarantined" not in counts


def _sunday(tmp_path, quarantined, real_failed, saved):
    report = RunReport("central-bank-corpus", "repec")
    counts = {"saved": saved, "error": quarantined + real_failed,
              "error-quarantined": quarantined}
    report.source("gb").record_saved_counts(counts)
    pipeline.judge_failure_share("repec:gb", counts, Config(data_dir=tmp_path), report)
    return report.finish()


def test_sunday_44_quarantined_retries_alone_stay_ok(tmp_path):
    assert _sunday(tmp_path, quarantined=44, real_failed=0, saved=3) == 0


def test_sunday_real_failures_just_under_the_threshold_stay_ok(tmp_path):
    # 5 real of 25 tried (20 %), with 44 quarantined retries left out
    assert _sunday(tmp_path, quarantined=44, real_failed=5, saved=20) == 0


def test_sunday_real_failures_just_over_the_threshold_degrade(tmp_path):
    # 6 real of 26 tried (23 %)
    assert _sunday(tmp_path, quarantined=44, real_failed=6, saved=20) == 3


def test_a_url_failing_its_first_nights_still_counts(tmp_path, monkeypatch):
    """Only a URL ALREADY quarantined before the save is left out: one that
    fails tonight (and may enter the quarantine tonight) is a real failure."""
    st, recs = _quarantined_storage(tmp_path, monkeypatch, dead=0, alive_ok=1, alive_dead=6)
    counts = st.save_many(recs)
    assert counts["error"] == 6 and counts.get("error-quarantined", 0) == 0


def test_the_bis_rule_leaves_quarantined_retries_out_too(tmp_path):
    cfg = Config(data_dir=tmp_path)
    assert pipeline.mass_failure({"saved": 3, "error": 44, "error-quarantined": 44}, cfg) is None
    assert pipeline.mass_failure({"saved": 20, "error": 50, "error-quarantined": 44}, cfg)


def test_is_held_by_the_night_threshold_whatever_the_retry_bypass(tmp_path, monkeypatch):
    from cb_corpus.quarantine import Quarantine
    monkeypatch.setenv("QUARANTINE_AFTER_NIGHTS", "3")
    q = Quarantine(Config(data_dir=tmp_path))
    url = "https://ex.test/dying.pdf"
    for night in ("2026-12-18", "2026-12-19"):
        q.record_failure(url, night)
    assert not q.is_held(url)                       # two nights: not yet
    q.record_failure(url, "2026-12-20")
    monkeypatch.setenv("QUARANTINE_RETRY", "1")
    assert q.is_held(url) and not q.is_quarantined(url)   # held, but retried on Sunday
    assert q.skipped_count() == 0                   # is_held never counts a skip
