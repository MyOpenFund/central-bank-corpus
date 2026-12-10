"""R13: legacy BIS speech rows (/review/rYYMMDDx) bridged to the Drupal URLs.

BIS 301s every old /review/ page (and .pdf) to /speeches/YYYYMMDD-<slug>,
often re-dated. The bridge stamps the new page (alt_source_urls) and PDF
(alt_urls) on the legacy row, add-only, so the Drupal walker skips it and
the legacy doc_id stays the only id for that speech.
"""
from __future__ import annotations

import csv
import json
import re
from datetime import date
from pathlib import Path

import pytest

from cb_corpus import pipeline
from cb_corpus.bis_bridge import bridge, legacy_rows, resolve_legacy
from cb_corpus.config import Config
from cb_corpus.http import Fetcher
from cb_corpus.models import DocRecord
from cb_corpus.runreport import RunReport
from cb_corpus.storage import Storage, iter_manifest_rows
from cb_corpus.taxonomy import DocType
from tests.conftest import pdf_body

FIX = Path(__file__).parent / "fixtures" / "bis"
S = "https://www.bis.org/speeches/"
AU_NEW = S + "20260730-additional-monetary-policy-tools-reflections-and-new-framework"
US_NEW = S + "20260817-outlook-us-and-alaskan-economies"
R = "https://www.bis.org/review/"


class Resp:
    def __init__(self, status_code, location=None):
        self.status_code = status_code
        self.headers = {"Location": location} if location else {}


def _legacy(code: str, bank: str, day: date, title: str) -> DocRecord:
    return DocRecord(bank_code=bank, doc_type=DocType.C1, title=title,
                     document_url=f"{R}{code}.pdf", source_url=f"{R}{code}.htm",
                     date=day, provenance="bis_index", mime_type="application/pdf",
                     date_precision="day")


LEGACY = [
    # BIS re-dated it to 07-30
    _legacy("r260701f", "au", date(2026, 7, 1), "Christopher Kent: Additional monetary "
            "policy tools - reflections and a new framework"),
    _legacy("r260813h", "us", date(2026, 8, 13),            # -> 08-17
            "Lisa D Cook: Outlook for the US and Alaskan economies"),
    _legacy("r260815z", "gb", date(2026, 8, 13),            # 404 at BIS
            "Andrew Bailey: Growth and regulation"),
    _legacy("r200101a", "gb", date(2020, 1, 1), "Someone: Old"),   # before the floor
]
HEADS = {
    R + "r260701f.htm": Resp(301, AU_NEW),
    R + "r260813h.htm": Resp(301, US_NEW),
    R + "r260815z.htm": Resp(404),
    R + "r200101a.htm": Resp(301, S + "20200101-old"),
}


def _storage(tmp_path, rows=LEGACY, **cfg_kw) -> Storage:
    st = Storage(Config(data_dir=tmp_path, html_to_pdf=False, **cfg_kw))
    st.fetcher.get_bytes = lambda url: (pdf_body(f"%PDF-1.4 {url}".encode()),
                                        "application/pdf")
    for rec in rows:
        assert st.save(rec) == "saved"
    return st


class HeadFetcher:
    def __init__(self, heads=HEADS):
        self.heads = heads
        self.calls: list[str] = []

    def head(self, url, *, allow_redirects=True):
        assert allow_redirects is False
        self.calls.append(url)
        val = self.heads[url]
        if isinstance(val, Exception):
            raise val
        return val


def _row(cfg, doc_id):
    return next(r for r in iter_manifest_rows(cfg) if r["doc_id"] == doc_id)


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr("cb_corpus.bis_bridge.time.sleep", lambda s: None)


# -- unit ----------------------------------------------------------------------

def test_resolve_legacy_retries_transient_errors():
    """2026-12-10 real dry-run: one read timeout among 257 requests held the
    whole Aug-Oct backfill back (overlap guard). A transient error is retried."""
    class Flaky(HeadFetcher):
        def __init__(self, answers):
            super().__init__({})
            self.answers = list(answers)

        def head(self, url, *, allow_redirects=True):
            self.calls.append(url)
            val = self.answers.pop(0)
            if isinstance(val, Exception):
                raise val
            return val
    f = Flaky([TimeoutError("read timed out"), Resp(502), Resp(301, AU_NEW)])
    assert resolve_legacy(f, R + "x.htm", retries=3)[:2] == ("resolved", AU_NEW)
    assert len(f.calls) == 3
    f = Flaky([Resp(503)] * 3)
    assert resolve_legacy(f, R + "x.htm", retries=3)[0] == "error" and len(f.calls) == 3
    f = Flaky([Resp(404)])
    assert resolve_legacy(f, R + "x.htm", retries=3)[0] == "not_found" and len(f.calls) == 1


def test_resolve_legacy_statuses():
    f = HeadFetcher({**HEADS,
                     R + "a.htm": Resp(302, "/speeches/20260101-relative"),
                     R + "b.htm": Resp(301, "https://www.bis.org/somewhere-else"),
                     R + "c.htm": Resp(503),
                     R + "d.htm": ConnectionError("reset"),
                     R + "e.htm": Resp(200)})
    assert resolve_legacy(f, R + "r260701f.htm")[:2] == ("resolved", AU_NEW)
    assert resolve_legacy(f, R + "a.htm")[:2] == ("resolved", S + "20260101-relative")
    assert resolve_legacy(f, R + "r260815z.htm")[0] == "not_found"
    assert resolve_legacy(f, R + "b.htm")[0] == "other_status"
    assert resolve_legacy(f, R + "e.htm")[0] == "other_status"
    assert resolve_legacy(f, R + "c.htm")[0] == "error"
    assert resolve_legacy(f, R + "d.htm")[0] == "error"


def test_legacy_rows_filters_c1_review_rows_by_date_and_bank(tmp_path):
    st = _storage(tmp_path)
    rows = list(legacy_rows(st, min_date=date(2026, 4, 2)))
    assert {r["source_url"] for r in rows} == {R + "r260701f.htm", R + "r260813h.htm",
                                              R + "r260815z.htm"}
    assert len(list(legacy_rows(st))) == 4
    assert [r["source_code"] for r in legacy_rows(st, banks={"au"})] == ["au"]
    assert len(list(legacy_rows(st, years=(2020, 2020)))) == 1


def test_bridge_write_stamps_resolved_rows_only(tmp_path):
    st = _storage(tmp_path)
    f = HeadFetcher()
    res = bridge(st, f, legacy_rows(st, min_date=date(2026, 4, 2)), write=True)
    assert res.counts == {"resolved": 2, "already_bridged": 0, "not_found": 1,
                          "other_status": 0, "mismatch": 0, "errors": 0}
    au = _row(st.cfg, LEGACY[0].doc_id)
    assert au["alt_source_urls"] == [AU_NEW]
    assert au["alt_urls"] == [AU_NEW + ".pdf"]
    # identity untouched
    assert au["document_url"] == R + "r260701f.pdf" and au["doc_id"] == LEGACY[0].doc_id
    assert not _row(st.cfg, LEGACY[2].doc_id).get("alt_urls")
    assert [u["source_url"] for u in res.unresolved] == [R + "r260815z.htm"]
    # in-memory indexes follow at once
    assert st.is_known_source_url(AU_NEW) and st.is_known_url(US_NEW + ".pdf")
    # a fresh Storage (next night) knows them from the manifest
    st2 = Storage(Config(data_dir=tmp_path))
    assert st2.is_known_source_url(US_NEW)


def test_bridge_dry_run_writes_nothing_but_reports_urls(tmp_path):
    st = _storage(tmp_path)
    res = bridge(st, HeadFetcher(), legacy_rows(st, min_date=date(2026, 4, 2)), write=False)
    assert res.counts["resolved"] == 2
    assert res.detail_urls == {AU_NEW, US_NEW}
    assert res.pdf_urls == {AU_NEW + ".pdf", US_NEW + ".pdf"}
    assert not any(r.get("alt_source_urls") for r in iter_manifest_rows(st.cfg))


def test_bridge_is_resumable(tmp_path):
    st = _storage(tmp_path)
    bridge(st, HeadFetcher(), legacy_rows(st, min_date=date(2026, 4, 2)), write=True)
    f = HeadFetcher()
    res = bridge(Storage(Config(data_dir=tmp_path)), f,
                 legacy_rows(Storage(Config(data_dir=tmp_path)), min_date=date(2026, 4, 2)),
                 write=True)
    assert res.counts["already_bridged"] == 2
    assert f.calls == [R + "r260815z.htm"]       # only the unresolved one again


def test_bridge_flushes_every_n_rows(tmp_path, monkeypatch):
    st = _storage(tmp_path, bis_bridge_flush_every=1)
    flushes = []
    real = st.stamp_alt_urls
    monkeypatch.setattr(st, "stamp_alt_urls",
                        lambda a, b=None: flushes.append(len(a)) or real(a, b))
    bridge(st, HeadFetcher(), legacy_rows(st, min_date=date(2026, 4, 2)), write=True)
    assert flushes == [1, 1]


def test_bridge_retries_errored_rows_in_a_second_pass(tmp_path):
    """2026-12-10 real dry-runs: the first request of the run failed three
    times in a row (timeout, then reset) and answered fine later."""
    st = _storage(tmp_path)

    class FirstFails(HeadFetcher):
        def head(self, url, *, allow_redirects=True):
            if url == R + "r260701f.htm" and self.calls.count(url) < 3:
                self.calls.append(url)
                raise ConnectionError("reset")
            return super().head(url, allow_redirects=allow_redirects)
    f = FirstFails()
    res = bridge(st, f, legacy_rows(st, min_date=date(2026, 4, 2)), write=True)
    assert res.counts["errors"] == 0 and res.counts["resolved"] == 2
    assert f.calls.count(R + "r260701f.htm") == 4         # 3 tries, then pass 2
    assert f.calls.index(R + "r260813h.htm") < len(f.calls) - 1   # deferred, not blocking
    assert _row(st.cfg, LEGACY[0].doc_id)["alt_source_urls"] == [AU_NEW]


def test_bridge_refuses_a_redirect_to_another_speech(tmp_path):
    """Real case 2026-12-10: r260730s (Andrew Bailey, "Growth and
    regulation", 2026-07-30) 301s to /speeches/20130712-challenges-
    prudential-regulation. Stamping it would make the row's fallback URL
    another speech."""
    st = _storage(tmp_path)
    wrong = S + "20130712-challenges-prudential-regulation"
    heads = {**HEADS, R + "r260813h.htm": Resp(301, wrong)}
    res = bridge(st, HeadFetcher(heads), legacy_rows(st, min_date=date(2026, 4, 2)),
                 write=True)
    assert res.counts["mismatch"] == 1 and res.counts["resolved"] == 1
    assert not _row(st.cfg, LEGACY[1].doc_id).get("alt_urls")
    [mm] = [u for u in res.unresolved if u["status"] == "mismatch"]
    assert mm["title"] == LEGACY[1].title and wrong in mm["detail"]


def test_title_match_score():
    from cb_corpus.bis_bridge import title_match
    assert title_match(S + "20260701-new-landscape-global-capital-flows-and-chinas-"
                       "high-level-opening-up", "Zhu Hexin: New landscape of global "
                       "capital flows and China's high-level opening-up") == 1.0
    assert title_match(S + "20260507-policy-rate-raised-425-percent",
                       "X: Policy rate raised to 4.25 percent") == 0.8
    assert title_match(S + "20130712-challenges-prudential-regulation",
                       "Andrew Bailey: Growth and regulation") < 0.5
    assert title_match(S + "20260505-forever-hawkish", "Ale&#353; Michl: Forever hawkish") == 1.0
    assert title_match(S + "20260505-economie-francaise", "X: L'économie française") == 1.0


def test_bridge_error_is_counted_and_listed(tmp_path):
    st = _storage(tmp_path)
    f = HeadFetcher({**HEADS, R + "r260813h.htm": Resp(500)})
    res = bridge(st, f, legacy_rows(st, min_date=date(2026, 4, 2)), write=True)
    assert res.counts["errors"] == 1 and res.counts["resolved"] == 1
    assert {u["status"] for u in res.unresolved} == {"error", "not_found"}
    assert res.max_legacy_date == date(2026, 8, 13)


# -- run_bis_sitemap: bridge before the walk ------------------------------------

def _site_pages():
    page = (FIX / "sitemap_page_excerpt.xml").read_text()
    detail_au = (FIX / "detail_20260730.html").read_text()
    detail_my = (FIX / "detail_20261208.html").read_text()
    ca = S + "20261203-canadas-monetary-policy-framework-trusted-anchor-uncertain-waters"
    us_detail = ('<meta name="citation_title" content="Outlook">'
                 '<meta name="citation_author" content="Lisa D Cook">'
                 '<meta name="description" content="Speech by Ms Lisa D Cook, Member of '
                 'the Board of Governors of the Federal Reserve System, at X">')
    ca_detail = ('<meta name="citation_title" content="Framework">'
                 '<meta name="description" content="Remarks by Mr Tiff Macklem, Governor '
                 'of the Bank of Canada, at Y">')
    return {"https://www.bis.org/sitemap.xml": page,
            AU_NEW: detail_au, US_NEW: us_detail,
            S + "20261208-expanding-opportunity-through-islamic-finance": detail_my,
            ca: ca_detail}


def _run(tmp_path, monkeypatch, heads=HEADS, dry_run=True):
    pages = _site_pages()
    calls: list[str] = []

    def get_text(self, url):
        calls.append(url)
        if url not in pages:
            raise AssertionError(f"unexpected url {url}")
        return pages[url]

    hf = HeadFetcher(heads)
    monkeypatch.setattr(Fetcher, "get_text", get_text)
    monkeypatch.setattr(Fetcher, "head", lambda self, url, allow_redirects=True:
                        hf.head(url, allow_redirects=allow_redirects))
    monkeypatch.setattr(Fetcher, "get_bytes", lambda self, url: (
        pdf_body(f"%PDF-1.4 {url}".encode()), "application/pdf"))
    report = RunReport("central-bank-corpus", "bis-sitemap")
    counts = pipeline.run_bis_sitemap(since=date(2026, 1, 1), until=date(2026, 12, 31),
                                      dry_run=dry_run,
                                      config=Config(data_dir=tmp_path, html_to_pdf=False),
                                      report=report, today=date(2026, 12, 10))
    return counts, report, calls, hf


def test_sitemap_run_bridges_legacy_rows_and_never_duplicates_them(tmp_path, monkeypatch):
    _storage(tmp_path)
    counts, report, calls, hf = _run(tmp_path, monkeypatch)
    # the two bridged legacy speeches are skipped before their detail fetch
    assert AU_NEW not in calls and US_NEW not in calls
    assert counts.get("dry-run") == 2          # my + ca only
    assert R + "r200101a.htm" not in hf.calls          # far before floor - margin
    stats = report.source("bis-sitemap")
    assert stats.skipped.get("bridge_unresolved") == 1
    assert stats.truncated is False


def test_sitemap_run_bridge_error_truncates_and_guards_the_overlap(tmp_path, monkeypatch):
    _storage(tmp_path)
    heads = {**HEADS, R + "r260813h.htm": Resp(500)}
    counts, report, calls, _ = _run(tmp_path, monkeypatch, heads=heads)
    # US could not be bridged: the guard drops every speech dated before
    # max legacy date (08-13) + 60 d, so no duplicate can slip through
    assert US_NEW not in calls
    assert counts.get("dry-run") == 2
    assert report.source("bis-sitemap").truncated is True
    assert report.finish() == 3


def test_sitemap_run_dry_run_persists_nothing(tmp_path, monkeypatch):
    _storage(tmp_path)
    _run(tmp_path, monkeypatch, dry_run=True)
    rows = list(iter_manifest_rows(Config(data_dir=tmp_path)))
    assert len(rows) == 4 and not any(r.get("alt_source_urls") for r in rows)


def test_sitemap_run_write_persists_bridge_and_saves_new_speeches(tmp_path, monkeypatch):
    _storage(tmp_path)
    counts, report, calls, _ = _run(tmp_path, monkeypatch, dry_run=False)
    assert counts.get("saved") == 2
    cfg = Config(data_dir=tmp_path)
    rows = list(iter_manifest_rows(cfg))
    assert len(rows) == 6                               # 4 legacy + my + ca
    assert len({r["doc_id"] for r in rows}) == 6
    assert _row(cfg, LEGACY[0].doc_id)["alt_source_urls"] == [AU_NEW]
    new = [r for r in rows if "/speeches/" in r["document_url"]]
    assert {r["source_code"] for r in new} == {"my", "ca"}
    # second night: everything known, no bridge request, no detail fetch
    counts2, _, calls2, hf2 = _run(tmp_path, monkeypatch, dry_run=False)
    assert counts2.get("saved", 0) == 0
    assert hf2.calls == [R + "r260815z.htm"]            # only the 404 row again
    assert [u for u in calls2 if "/speeches/" in u] == []


# -- bis-bridge command ----------------------------------------------------------

def test_run_bis_bridge_writes_csv_report_and_rc(tmp_path, monkeypatch):
    _storage(tmp_path)
    heads = {**HEADS, R + "r200101a.htm": Resp(502)}
    hf = HeadFetcher(heads)
    monkeypatch.setattr(Fetcher, "head", lambda self, url, allow_redirects=True:
                        hf.head(url, allow_redirects=allow_redirects))
    cfg = Config(data_dir=tmp_path)
    report = RunReport("central-bank-corpus", "bis-bridge")
    counts = pipeline.run_bis_bridge(write=True, config=cfg, report=report)
    assert counts == {"resolved": 2, "already_bridged": 0, "not_found": 1,
                      "other_status": 0, "mismatch": 0, "errors": 1}
    with open(cfg.reports_dir / "bis_bridge_unresolved.csv") as fh:
        rows = list(csv.DictReader(fh))
    assert {r["status"] for r in rows} == {"not_found", "error"}
    assert set(rows[0]) >= {"doc_id", "bank", "date", "title", "source_url", "status",
                            "detail"}
    assert report.finish() == 3                 # an error: re-run to finish


def test_run_bis_bridge_dry_run_and_years(tmp_path, monkeypatch):
    _storage(tmp_path)
    hf = HeadFetcher()
    monkeypatch.setattr(Fetcher, "head", lambda self, url, allow_redirects=True:
                        hf.head(url, allow_redirects=allow_redirects))
    cfg = Config(data_dir=tmp_path)
    counts = pipeline.run_bis_bridge(write=False, years=(2020, 2020), config=cfg)
    assert counts["resolved"] == 1 and hf.calls == [R + "r200101a.htm"]
    assert not any(r.get("alt_urls") for r in iter_manifest_rows(cfg))


def test_cli_bis_bridge_is_a_reporting_command(tmp_path, monkeypatch):
    from cb_corpus import cli
    monkeypatch.setattr(cli, "_runs_path", lambda: tmp_path / "runs.jsonl")
    seen = {}

    def fake(**kw):
        seen.update(kw)
        return {"resolved": 0, "already_bridged": 0, "not_found": 0,
                "other_status": 0, "mismatch": 0, "errors": 0}
    monkeypatch.setattr(cli, "run_bis_bridge", fake)
    assert cli.main(["bis-bridge", "--years", "2024-2025", "--banks", "gb"]) == 0
    assert seen["write"] is False and seen["years"] == (2024, 2025)
    assert seen["banks"] == {"gb"}
    row = json.loads((tmp_path / "runs.jsonl").read_text().splitlines()[-1])
    assert row["command"] == "bis-bridge"


# -- twin Drupal pages (one speech, two /speeches/ nodes) ---------------------------
# Real case 2026-12-10: r260701e (cn, Zhu Hexin) 301s to
# /speeches/20260701-new-landscape-..., and BIS also serves
# /speeches/20260617-new-landscape-... for the same speech (8 such pairs
# dated 2026-06+ in the sitemap). The redirect cannot see the second node.

AU_TWIN = S + "20260722-additional-monetary-policy-tools-reflections-and-new-framework"


def _no_pdf_anchor(name):
    """The real page links its own <page>.pdf; a twin node links ITS own."""
    html = (FIX / name).read_text()
    return re.sub(r'<a\s[^>]*\.pdf".*?</a>', "", html, flags=re.S)


def _twin_site(extra_locs, extra_pages):
    pages = _site_pages()
    page = pages["https://www.bis.org/sitemap.xml"]
    blocks = "".join(f"<url><loc>{u}</loc></url>" for u in extra_locs)
    pages["https://www.bis.org/sitemap.xml"] = page.replace("</urlset>", blocks + "</urlset>")
    pages.update(extra_pages)
    return pages


def _run_pages(tmp_path, monkeypatch, pages, dry_run):
    calls: list[str] = []

    def get_text(self, url):
        calls.append(url)
        if url not in pages:
            raise AssertionError(f"unexpected url {url}")
        return pages[url]
    hf = HeadFetcher(HEADS)
    monkeypatch.setattr(Fetcher, "get_text", get_text)
    monkeypatch.setattr(Fetcher, "head", lambda self, url, allow_redirects=True:
                        hf.head(url, allow_redirects=allow_redirects))
    monkeypatch.setattr(Fetcher, "get_bytes", lambda self, url: (
        pdf_body(f"%PDF-1.4 {url}".encode()), "application/pdf"))
    report = RunReport("central-bank-corpus", "bis-sitemap")
    counts = pipeline.run_bis_sitemap(since=date(2026, 1, 1), dry_run=dry_run,
                                      config=Config(data_dir=tmp_path, html_to_pdf=False),
                                      report=report, today=date(2026, 12, 10))
    return counts, report, calls


def test_twin_page_of_a_bridged_legacy_speech_is_skipped_and_stamped(tmp_path, monkeypatch):
    _storage(tmp_path)
    pages = _twin_site([AU_TWIN], {AU_TWIN: _no_pdf_anchor("detail_20260730.html")})
    counts, report, calls = _run_pages(tmp_path, monkeypatch, pages, dry_run=False)
    assert counts.get("saved") == 2                       # my + ca, not the twin
    stats = report.source("bis-sitemap")
    assert stats.skipped.get("twin_page") == 1
    cfg = Config(data_dir=tmp_path)
    assert _row(cfg, LEGACY[0].doc_id)["alt_source_urls"] == [AU_NEW, AU_TWIN]
    # next night: the twin is known before its detail fetch
    _, report2, calls2 = _run_pages(tmp_path, monkeypatch, pages, dry_run=False)
    assert AU_TWIN not in calls2
    assert report2.source("bis-sitemap").skipped.get("twin_page") is None


def test_twin_rule_in_dry_run_and_among_new_speeches(tmp_path, monkeypatch):
    _storage(tmp_path)
    detail_my = _no_pdf_anchor("detail_20261208.html")
    my_twin = S + "20261120-expanding-opportunity-through-islamic-finance"
    detail_au = _no_pdf_anchor("detail_20260730.html")
    pages = _twin_site([AU_TWIN, my_twin], {AU_TWIN: detail_au, my_twin: detail_my})
    counts, report, _ = _run_pages(tmp_path, monkeypatch, pages, dry_run=True)
    assert counts.get("dry-run") == 2                     # my (once) + ca
    assert report.source("bis-sitemap").skipped.get("twin_page") == 2


def test_unbridged_legacy_row_owns_its_drupal_page_by_title(tmp_path, monkeypatch):
    """r260815z (gb, Bailey, "Growth and regulation") cannot be bridged
    (404 here, a wrong redirect in real life); its Drupal page
    /speeches/20260731-growth-and-regulation must not become a second row."""
    _storage(tmp_path)
    bailey = S + "20260731-growth-and-regulation"
    detail = ('<meta name="citation_title" content="Growth and regulation">'
              '<meta name="citation_author" content="Andrew Bailey">'
              '<meta name="description" content="Speech by Mr Andrew Bailey, Governor '
              'of the Bank of England, at X">')
    pages = _twin_site([bailey], {bailey: detail})
    counts, report, _ = _run_pages(tmp_path, monkeypatch, pages, dry_run=False)
    assert counts.get("saved") == 2                        # my + ca
    stats = report.source("bis-sitemap")
    assert stats.skipped.get("twin_page") == 1
    assert bailey in stats.skip_samples["twin_page"][0]
    row = _row(Config(data_dir=tmp_path), LEGACY[2].doc_id)
    assert row["alt_source_urls"] == [bailey]              # known next night


def test_same_tail_other_bank_or_far_apart_is_not_a_twin(tmp_path, monkeypatch):
    _storage(tmp_path)
    detail_au = _no_pdf_anchor("detail_20260730.html")
    other_bank = S + "20260725-additional-monetary-policy-tools-reflections-and-new-framework"
    far = S + "20261120-additional-monetary-policy-tools-reflections-and-new-framework"
    ca_like = detail_au.replace("Reserve Bank of Australia", "Bank of Canada")
    pages = _twin_site([other_bank, far], {other_bank: ca_like, far: detail_au})
    counts, report, _ = _run_pages(tmp_path, monkeypatch, pages, dry_run=True)
    assert counts.get("dry-run") == 4                     # my, ca, other_bank, far
    assert report.source("bis-sitemap").skipped.get("twin_page") is None
