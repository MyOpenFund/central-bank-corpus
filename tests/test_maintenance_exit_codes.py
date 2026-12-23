"""TASK-86 (deep review 12-03: "Maintenance commands always exit 0"): a
maintenance command whose run left something undone exits 3 (degraded, the
run-report doctrine), 0 when everything it handled succeeded."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from cb_corpus import cli
from cb_corpus import pipeline
from cb_corpus.config import Config
from cb_corpus.runreport import RunReport


@pytest.mark.parametrize("counts,rc", [
    ({"matched": 3, "reindexed": 3, "skip": 0, "unmatched": 7}, 0),   # unmatched is a fact
    ({"matched": 3, "reindexed": 2, "error": 1}, 3),
    ({"matched": 3, "reindexed": 2, "bad-content": 1}, 3),
    ({"matched": 0, "failed_banks": 1}, 3),
    ({"matched": 0, "discovery_errors": 2}, 3),
])
def test_reindex_from_disk_native(monkeypatch, counts, rc):
    monkeypatch.setattr(cli, "reindex_native_from_disk", lambda **k: dict(counts))
    assert cli.main(["reindex-from-disk"]) == rc


@pytest.mark.parametrize("counts,rc", [
    ({"matched": 5, "reindexed": 5}, 0),
    ({"matched": 5, "reindexed": 4, "bad-content": 1}, 3),
])
def test_reindex_from_disk_bis(monkeypatch, counts, rc):
    monkeypatch.setattr(cli, "reindex_bis_from_disk", lambda **k: dict(counts))
    assert cli.main(["reindex-from-disk", "--source", "bis-sitemap"]) == rc


@pytest.mark.parametrize("counts,rc", [
    ({"converted": 4, "skip-not-html": 90, "refused": 0}, 0),
    ({"converted": 4, "error": 1, "refused": 0}, 3),
    ({"converted": 4, "refused": 1}, 3),
    ({"converted": 4, "no-text": 1, "refused": 0}, 3),
])
def test_convert_html(monkeypatch, counts, rc):
    monkeypatch.setattr(cli, "convert_existing", lambda **k: dict(counts))
    assert cli.main(["convert-html"]) == rc


@pytest.mark.parametrize("counts,rc", [
    ({"recovered": 2, "already-pdf": 1, "skip": 9, "refused": 0}, 0),
    ({"recovered": 2, "still-fail": 1, "refused": 0}, 3),
    ({"recovered": 2, "refused": 1}, 3),
    ({"recovered": 0, "no-text": 1, "refused": 0}, 3),
])
def test_retry_html(monkeypatch, counts, rc):
    monkeypatch.setattr(cli, "retry_failed", lambda **k: dict(counts))
    assert cli.main(["retry-html"]) == rc


def _sweep_summary(**over):
    from cb_corpus.orphans import SweepSummary
    base = dict(dry_run=True, banks=[], files_seen=10, orphans=2, duplicates=1, unindexed=0,
                moved=0, move_failed=0, bytes_duplicates=0, report_path="r.csv",
                started_at="t0", finished_at="t1")
    base.update(over)
    return SweepSummary(**base)


@pytest.mark.parametrize("over,rc", [
    ({}, 0),                                   # orphans found: a finding, not a failure
    ({"move_failed": 1}, 3),
    ({"hash_failed": 1}, 3),
    ({"temps_move_failed": 1}, 3),
])
def test_sweep_orphans(monkeypatch, over, rc):
    from cb_corpus import orphans
    monkeypatch.setattr(orphans, "sweep_orphans", lambda *a, **k: _sweep_summary(**over))
    assert cli.main(["sweep-orphans"]) == rc


@pytest.mark.parametrize("counts,rc", [
    ({"replaced": 2, "already-fixed": 1}, 0),
    ({"replaced": 2, "error": 1}, 3),
    ({"would-replace": 1, "unresolved": 1}, 3),
])
def test_replace_artifact(monkeypatch, tmp_path, counts, rc):
    from cb_corpus import replace_artifact as ra
    plan = tmp_path / "plan.csv"
    plan.write_text("doc_id,action\n")
    summary = ra.ReplaceSummary(dry_run=True, plan=str(plan), csv_path=str(tmp_path / "out.csv"))
    summary.counts = dict(counts)
    monkeypatch.setattr(ra, "replace_artifacts", lambda *a, **k: summary)
    assert cli.main(["replace-artifact", "--plan", str(plan)]) == rc


@pytest.mark.parametrize("results,rc", [
    ({"gb": {"recovered": 3, "skip": 2}, "fr": {"recovered": 1}}, 0),
    ({"gb": {"recovered": 3}, "fr": {"error": 1}}, 3),
])
def test_recover_downloads(monkeypatch, results, rc):
    from cb_corpus import recover
    monkeypatch.setattr(recover, "run_recover_downloads", lambda **k: results)
    assert cli.main(["recover-downloads"]) == rc


# ---- reindex native: a crashed bank and discovery errors are counted --

def test_reindex_native_counts_a_crashed_bank_and_discovery_errors(tmp_path, monkeypatch):
    calls = []

    class Broken:
        errors = []

        def discover_all(self, **k):
            raise RuntimeError("adapter exploded")

    class Noisy:
        errors = [{"bank": "bb", "context": "A1 listing", "error": "HTTP 500"}]

        def discover_all(self, **k):
            return iter(())

    monkeypatch.setattr(pipeline, "get_adapter",
                        lambda code, f: (calls.append(code), Broken() if code == "aa" else Noisy())[1])
    monkeypatch.setattr(pipeline, "_disk_missing_index", lambda *a, **k: {"x": object()})
    counts = pipeline.reindex_native_from_disk(bank_codes=["aa", "bb"], dry_run=True,
                                               config=Config(data_dir=tmp_path))
    assert calls == ["aa", "bb"]
    assert counts["failed_banks"] == 1 and counts["discovery_errors"] == 1


# ---- RePEc: paper pages that could not be fetched count in the share --

def _repec_share(tmp_path, monkeypatch, saved, error, page_failed):
    from cb_corpus.storage import Storage
    from cb_corpus.sources import repec
    code = next(iter(repec.SERIES))

    def save_many(self, recs, **k):
        return {"saved": saved, "error": error}
    monkeypatch.setattr(Storage, "save_many", save_many)
    monkeypatch.setattr(repec.RePEcDiscovery, "discover_bank", lambda self, c, **k: iter(()))
    report = RunReport("central-bank-corpus", "repec")
    for _ in range(page_failed):
        report.source(code).record_skip("paper_fetch_failed", "https://ideas.repec.org/p/x")
    pipeline.run_repec(bank_codes=[code], dry_run=False, config=Config(data_dir=tmp_path),
                       report=report)
    return report.finish()


def test_repec_paper_pages_refused_count_in_the_share(tmp_path, monkeypatch):
    # 1 new document, 41 paper pages refused (12-21 I5): degraded
    assert _repec_share(tmp_path, monkeypatch, saved=1, error=0, page_failed=41) == 3


def test_repec_a_few_refused_pages_stay_under_the_threshold(tmp_path, monkeypatch):
    # 5 of 25 = 20 %: not more than 20 %
    assert _repec_share(tmp_path, monkeypatch, saved=20, error=0, page_failed=5) == 0
