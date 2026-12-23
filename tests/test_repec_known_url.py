"""RePEc never mints a second row for a paper another row already owns (TASK-78).

The nightly `repec` job skipped a paper only when its IDEAS page was known.
A paper the ECB adapter had already saved natively came back from RePEc under
a different spelling of the same PDF URL (`https://www.ecb.europa.eu//pub/...`):
a new doc_id, a download, and, when the bytes differed, a second row (wp3250,
op389, wp3299). Now a RePEc record whose `document_url` is, normalized, the
`document_url` of another row is not saved; its IDEAS page is stamped on that
row, as duplicate-content stamping does, so the next night skips it at the page.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date

import pytest

from cb_corpus import pipeline
from cb_corpus.config import Config
from cb_corpus.models import DocRecord, compute_doc_id
from cb_corpus.sources.repec import RePEcDiscovery
from cb_corpus.storage import iter_manifest_rows
from cb_corpus.taxonomy import DocType
from tests.conftest import pdf_body

NATIVE = "https://www.ecb.europa.eu/pub/pdf/scpwps/ecb.wp3299~01776adb36.en.pdf"
SLASHED = "https://www.ecb.europa.eu//pub/pdf/scpwps/ecb.wp3299~01776adb36.en.pdf"
IDEAS_PAGE = "https://ideas.repec.org/p/ecb/ecbwps/20263299.html"
BODY = pdf_body(b"%PDF-1.7 wp3299")


def _row(doc_id, url, *, doc_type="D1", source_url="", alt_urls=None, html_path=None,
         content=BODY):
    return {"doc_id": doc_id, "corpus": "central-bank", "source_code": "ecb",
            "doc_type": doc_type, "title": doc_id, "document_url": url,
            "source_url": source_url, "mime_type": "application/pdf",
            "sha256": hashlib.sha256(content).hexdigest(),
            "local_path": f"raw/ecb/{doc_type}/2026/{doc_id}.pdf",
            "html_path": html_path, "alt_urls": list(alt_urls or []),
            "date": "2026-10-14", "date_precision": "day", "provenance": "bank_site"}


def _setup(tmp_path, rows):
    cfg = Config(data_dir=tmp_path / "data")
    cfg.manifest_dir.mkdir(parents=True, exist_ok=True)
    for r in rows:
        p = cfg.data_dir / r["local_path"]
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(BODY)
    cfg.manifest_file("ecb").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return cfg


def _rec(url, *, page=IDEAS_PAGE, doc_type=DocType.D1):
    return DocRecord(bank_code="ecb", doc_type=doc_type, title="Paper", document_url=url,
                     source_url=page, date=date(2026, 10, 1), provenance="repec_discovery",
                     mime_type="application/pdf", date_precision="month",
                     date_source="repec")


class NoDownload:
    """The storage fetcher: any download is a test failure."""
    def __init__(self, *a, **k):
        pass

    def __getattr__(self, name):
        def fail(*a, **k):
            raise AssertionError(f"unexpected download call {name}{a}")
        return fail


@pytest.fixture
def repec(monkeypatch):
    """Make RePEc discovery yield the canned records in `repec.recs`."""
    class Box:
        recs: list = []
    monkeypatch.setattr(RePEcDiscovery, "discover_bank",
                        lambda self, code, **kw: iter(Box.recs))
    monkeypatch.setattr(pipeline, "Fetcher", NoDownload, raising=False)
    return Box


def _rows(cfg):
    return {r["doc_id"]: r for r in iter_manifest_rows(cfg)}


def test_a_slash_variant_of_a_native_paper_is_stamped_not_saved(tmp_path, repec, capsys):
    owner = _row("native3299", NATIVE,
                 source_url="https://www.ecb.europa.eu/foedb/dbs/foedb/publications.en")
    cfg = _setup(tmp_path, [owner])
    repec.recs = [_rec(SLASHED)]
    counts = pipeline.run_repec(["ecb"], dry_run=False, config=cfg)
    rows = _rows(cfg)
    assert set(rows) == {"native3299"}                       # no second row
    # The spelling normalizes to the owner's own URL: already known, not added.
    assert rows["native3299"]["alt_urls"] == []
    assert rows["native3299"]["alt_source_urls"] == [IDEAS_PAGE]
    assert "[repec:ecb] known-url: 1" in capsys.readouterr().err
    assert counts["ecb"].get("saved", 0) == 0


def test_an_alt_url_match_alone_goes_to_save(tmp_path, repec, monkeypatch):
    # alt_urls are no identity (a language version, a revision can share one):
    # a record matching only an alternate is left to save() and its content
    # dedup, as before.
    legacy = "https://www.ecb.europa.eu/pub/pdf/scpwps/ecbwp3299.pdf"
    cfg = _setup(tmp_path, [_row("native3299", NATIVE, alt_urls=[legacy])])
    saved = []
    from cb_corpus.storage import Storage
    monkeypatch.setattr(Storage, "save", lambda self, rec, dry_run=False: (
        saved.append(rec.document_url) or "saved"))
    repec.recs = [_rec(legacy)]
    pipeline.run_repec(["ecb"], dry_run=False, config=cfg)
    assert saved == [legacy]


def test_report_mode_counts_the_kept_out_record(tmp_path, repec):
    from cb_corpus.runreport import RunReport
    cfg = _setup(tmp_path, [_row("native3299", NATIVE)])
    repec.recs = [_rec(SLASHED)]
    report = RunReport("central-bank-corpus", "repec")
    pipeline.run_repec(["ecb"], dry_run=False, config=cfg, report=report)
    src = report.source("ecb")
    assert src.skipped == {"known_url": 1} and src.skip_samples["known_url"] == [SLASHED]
    assert src.docs_new == 0
    assert _rows(cfg)["native3299"]["alt_source_urls"] == [IDEAS_PAGE]


def test_a_failed_stamp_warns_and_the_walk_goes_on(tmp_path, repec, monkeypatch, capsys):
    cfg = _setup(tmp_path, [_row("native3299", NATIVE)])
    other = "https://www.ecb.europa.eu/pub/pdf/scpwps/ecb.wp3300~aa.en.pdf"
    from cb_corpus.storage import Storage

    def boom(self, *a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(Storage, "stamp_duplicates", boom)
    saved = []
    monkeypatch.setattr(Storage, "save", lambda self, rec, dry_run=False: (
        saved.append(rec.document_url) or "saved"))
    repec.recs = [_rec(SLASHED), _rec(other, page="https://ideas.repec.org/p/ecb/ecbwps/20263300.html")]
    pipeline.run_repec(["ecb"], dry_run=False, config=cfg)
    assert saved == [other]                                   # the walk went on
    err = capsys.readouterr().err
    assert "known-url stamp on native3299 failed: OSError: disk full" in err
    assert "[repec:ecb] known-url: 1" in err and "0 stamped on the owner" in err


def test_the_next_night_skips_the_paper_page(tmp_path, repec):
    cfg = _setup(tmp_path, [_row("native3299", NATIVE)])
    repec.recs = [_rec(SLASHED)]
    pipeline.run_repec(["ecb"], dry_run=False, config=cfg)
    seen = {}

    def discover(self, code, skip_url=None, **kw):
        seen["skipped"] = skip_url(IDEAS_PAGE)
        return iter(())
    import pytest as _pytest
    mp = _pytest.MonkeyPatch()
    mp.setattr(RePEcDiscovery, "discover_bank", discover)
    try:
        pipeline.run_repec(["ecb"], dry_run=False, config=cfg)
    finally:
        mp.undo()
    assert seen["skipped"] is True


def test_dry_run_skips_but_writes_nothing(tmp_path, repec, capsys):
    cfg = _setup(tmp_path, [_row("native3299", NATIVE)])
    before = cfg.manifest_file("ecb").read_bytes()
    repec.recs = [_rec(SLASHED)]
    pipeline.run_repec(["ecb"], dry_run=True, config=cfg)
    assert cfg.manifest_file("ecb").read_bytes() == before
    assert "[repec:ecb] known-url: 1" in capsys.readouterr().err


def test_the_record_own_row_still_goes_to_save(tmp_path, repec):
    # The paper IS this row (same raw URL, same doc_id): save() reports it as
    # already indexed, as before; nothing is stamped.
    own = _row(compute_doc_id("ecb", DocType.D1, SLASHED), SLASHED)
    cfg = _setup(tmp_path, [own])
    before = cfg.manifest_file("ecb").read_bytes()
    repec.recs = [_rec(SLASHED)]
    counts = pipeline.run_repec(["ecb"], dry_run=False, config=cfg)
    assert cfg.manifest_file("ecb").read_bytes() == before
    assert counts["ecb"].get("skip", 0) == 1


def test_an_html_owner_keeps_the_record_out_but_is_not_stamped(tmp_path, repec):
    # Same rule as duplicate-content stamping: an HTML-rendered owner is never
    # stamped (is_stampable_owner); the paper is still not saved a second time.
    url = "https://www.ecb.europa.eu/press/blog/date/2023/html/ecb.blog230824~362178a805.en.html"
    owner = _row("blog", url, doc_type="D3", html_path="raw/ecb/D3/2026/blog.html")
    cfg = _setup(tmp_path, [owner])
    before = cfg.manifest_file("ecb").read_bytes()
    repec.recs = [_rec(url.replace(".eu/", ".eu//"), doc_type=DocType.D3)]
    pipeline.run_repec(["ecb"], dry_run=False, config=cfg)
    assert cfg.manifest_file("ecb").read_bytes() == before


def test_an_unknown_url_is_saved_as_before(tmp_path, repec, monkeypatch):
    cfg = _setup(tmp_path, [_row("native3299", NATIVE)])
    other = "https://www.ecb.europa.eu/pub/pdf/scpwps/ecb.wp3300~aa.en.pdf"
    saved = []
    from cb_corpus.storage import Storage
    monkeypatch.setattr(Storage, "save", lambda self, rec, dry_run=False: (
        saved.append(rec.document_url) or "saved"))
    repec.recs = [_rec(SLASHED), _rec(other, page="https://ideas.repec.org/p/ecb/ecbwps/20263300.html")]
    pipeline.run_repec(["ecb"], dry_run=False, config=cfg)
    assert saved == [other]
