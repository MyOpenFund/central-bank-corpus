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
    assert resolve_legacy(f, R + "c.htm")[0] == "error"
    assert resolve_legacy(f, R + "d.htm")[0] == "error"
    # review finding 2: a 200 is not an answer the bridge understands
    assert resolve_legacy(f, R + "e.htm")[0] == "error"


@pytest.mark.parametrize("code", [403, 408, 429, 400])
def test_throttled_or_refused_bridge_request_is_an_error(code):
    """Review finding 2: a 429/403 run used to end rc 0 with nothing bridged."""
    f = HeadFetcher({R + "x.htm": Resp(code)})
    assert resolve_legacy(f, R + "x.htm")[0] == "error"


@pytest.mark.parametrize("location", [
    "http://www.bis.org/speeches/20260101-x",
    "https://bis.org/speeches/20260101-x",
    "https://WWW.BIS.ORG/speeches/20260101-x",
    "https://www.bis.org/speeches/20260101-x/",
    "https://www.bis.org/speeches/20260101-x#top",
    "https://www.bis.org/speeches/20260101-x?utm=1",
])
def test_redirect_spellings_are_normalised(location):
    f = HeadFetcher({R + "x.htm": Resp(301, location)})
    assert resolve_legacy(f, R + "x.htm")[:2] == ("resolved", S + "20260101-x")


@pytest.mark.parametrize("location", [
    "https://www.bis.org/speeches/20260101-Odd_Slug",
    "https://www.bis.org/fr/speeches/20260101-x",
    "https://www.bis.org/speeches/2026-x",
])
def test_redirect_to_an_unreadable_speech_page_is_loud(location):
    """Review finding 6: a redirect that reaches /speeches/ but does not
    parse must not pass as a quiet other_status."""
    f = HeadFetcher({R + "x.htm": Resp(301, location)})
    assert resolve_legacy(f, R + "x.htm", retries=3)[0] == "unreadable"
    assert len(f.calls) == 1                      # permanent: not retried


def test_circuit_breaker_stops_requests_after_consecutive_errors(tmp_path):
    """Second review M2: a blocked 17.8k-row run must not send ~6 HEADs a row."""
    st = _storage(tmp_path, bis_bridge_max_consecutive_errors=2)
    f = HeadFetcher({u: Resp(429) for u in HEADS})
    res = bridge(st, f, legacy_rows(st), write=True)
    assert res.counts["errors"] == 4
    assert len(f.calls) == 2 * st.cfg.max_retries     # then no more request
    assert any("consecutive errors" in u["detail"] for u in res.unresolved)


def test_is_bridged_needs_the_new_pdf_too():
    """Review finding 3: a row holding only the page used to count as
    bridged, so its PDF alt URL was never stamped."""
    from cb_corpus.bis_bridge import is_bridged
    assert not is_bridged({"alt_source_urls": [AU_NEW]})
    assert not is_bridged({"alt_urls": [AU_NEW + ".pdf"]})
    assert is_bridged({"alt_source_urls": [AU_NEW], "alt_urls": [AU_NEW + ".pdf"]})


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
                          "other_status": 0, "mismatch": 0, "unreadable": 0, "errors": 0}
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
                 'the Board of Governors of the Federal Reserve System, at X">'
                 '<div class="hero-publication__buttons"></div>')
    ca_detail = ('<meta name="citation_title" content="Framework">'
                 '<meta name="description" content="Remarks by Mr Tiff Macklem, Governor '
                 'of the Bank of Canada, at Y">'
                 '<div class="hero-publication__buttons"></div>')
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
                      "other_status": 0, "mismatch": 0, "unreadable": 0, "errors": 1}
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
                "other_status": 0, "mismatch": 0, "unreadable": 0, "errors": 0}
    monkeypatch.setattr(cli, "run_bis_bridge", fake)
    assert cli.main(["bis-bridge", "--years", "2024-2025", "--banks", "gb"]) == 0
    assert seen["write"] is False and seen["years"] == (2024, 2025)
    assert seen["banks"] == {"gb"}
    row = json.loads((tmp_path / "runs.jsonl").read_text().splitlines()[-1])
    assert row["command"] == "bis-bridge"


# -- twin Drupal pages (one speech, two /speeches/ nodes) ---------------------------
# Real case 2026-12-10: r260701e (cn, Zhu Hexin) 301s to
# /speeches/20260701-new-landscape-..., and BIS also serves
# /speeches/20260617-new-landscape-... for the same speech. The two Drupal
# PDFs are byte-identical (the storage sha256 dedup handles twins between
# Drupal pages), but not identical to the legacy file (so a twin of a
# LEGACY row needs a metadata rule: same bank, same speaker, same title,
# slug date within Config.bis_twin_days of the row's date).

AU_TWIN = S + "20260722-additional-monetary-policy-tools-reflections-and-new-framework"


def _no_pdf_anchor(name):
    """The real page links its own <page>.pdf; a twin node links ITS own."""
    html = (FIX / name).read_text()
    return re.sub(r'<a\s[^>]*\.pdf".*?</a>', "", html, flags=re.S)


def _twin_page(name, url):
    """A real page as the twin node `url` serves it: linking its own PDF."""
    return _no_pdf_anchor(name).replace("</body>", f'<a href="{url}.pdf">PDF</a></body>')


def _page(author, title, institution):
    return (f'<meta name="citation_title" content="{title}">'
            f'<meta name="citation_author" content="{author}">'
            f'<meta name="description" content="Speech by {author}, Governor '
            f'of the {institution}, at X">'
            f'<div class="hero-publication__buttons"></div>')


def _twin_site(extra_locs, extra_pages):
    pages = _site_pages()
    page = pages["https://www.bis.org/sitemap.xml"]
    blocks = "".join(f"<url><loc>{u}</loc></url>" for u in extra_locs)
    pages["https://www.bis.org/sitemap.xml"] = page.replace("</urlset>", blocks + "</urlset>")
    pages.update(extra_pages)
    return pages


def _patch(monkeypatch, pages, same_bytes=()):
    calls: list[str] = []

    def get_text(self, url):
        calls.append(url)
        if url not in pages:
            raise AssertionError(f"unexpected url {url}")
        return pages[url]

    def get_bytes(self, url):
        key = "twin" if url in same_bytes else url
        return pdf_body(f"%PDF-1.4 {key}".encode()), "application/pdf"
    hf = HeadFetcher(HEADS)
    monkeypatch.setattr(Fetcher, "get_text", get_text)
    monkeypatch.setattr(Fetcher, "head", lambda self, url, allow_redirects=True:
                        hf.head(url, allow_redirects=allow_redirects))
    monkeypatch.setattr(Fetcher, "get_bytes", get_bytes)
    return calls


def _run_pages(tmp_path, monkeypatch, pages, dry_run, same_bytes=()):
    calls = _patch(monkeypatch, pages, same_bytes)
    report = RunReport("central-bank-corpus", "bis-sitemap")
    counts = pipeline.run_bis_sitemap(since=date(2026, 1, 1), dry_run=dry_run,
                                      config=Config(data_dir=tmp_path, html_to_pdf=False),
                                      report=report, today=date(2026, 12, 10))
    return counts, report, calls


def test_twin_page_of_a_legacy_speech_is_skipped_and_stamped(tmp_path, monkeypatch):
    _storage(tmp_path)
    pages = _twin_site([AU_TWIN], {AU_TWIN: _twin_page("detail_20260730.html", AU_TWIN)})
    counts, report, calls = _run_pages(tmp_path, monkeypatch, pages, dry_run=False)
    assert counts.get("saved") == 2                       # my + ca, not the twin
    stats = report.source("bis-sitemap")
    assert stats.skipped.get("twin_page") == 1
    row = _row(Config(data_dir=tmp_path), LEGACY[0].doc_id)
    assert row["alt_source_urls"] == [AU_NEW, AU_TWIN]
    assert row["alt_urls"] == [AU_NEW + ".pdf", AU_TWIN + ".pdf"]
    # next night: the twin is known before its detail fetch
    _, report2, calls2 = _run_pages(tmp_path, monkeypatch, pages, dry_run=False)
    assert AU_TWIN not in calls2
    assert report2.source("bis-sitemap").skipped.get("twin_page") is None


@pytest.mark.parametrize("same_pdf", [True, False])
def test_twins_between_new_drupal_pages_keep_one_row(tmp_path, monkeypatch, same_pdf):
    """Two Drupal nodes of one speech share their description (checked on
    the real new-landscape and winter-olympics pairs) and, on the pair
    measured, their PDF bytes. The walk keeps the first page; the second is
    stamped on it -- also if the PDFs differ by a byte (second review I3)."""
    _storage(tmp_path)
    my_twin = S + "20261120-expanding-opportunity-through-islamic-finance"
    my = S + "20261208-expanding-opportunity-through-islamic-finance"
    pages = _twin_site([my_twin], {my_twin: _twin_page("detail_20261208.html", my_twin)})
    counts, _, _ = _run_pages(tmp_path, monkeypatch, pages, dry_run=False,
                              same_bytes={my + ".pdf", my_twin + ".pdf"} if same_pdf else ())
    assert counts.get("saved") == 2                       # my + ca
    rows = [r for r in iter_manifest_rows(Config(data_dir=tmp_path))
            if r["source_code"] == "my"]
    assert len(rows) == 1 and my_twin + ".pdf" in rows[0]["alt_urls"]


def test_same_title_other_speaker_is_not_a_twin(tmp_path, monkeypatch):
    """Review finding 1: a slug shared by two speakers ("economic-outlook")
    used to drop the second speech at rc 0."""
    _storage(tmp_path)
    waller = S + "20260820-outlook-us-and-alaskan-economies"
    pages = _twin_site([waller], {waller: _page(
        "Christopher J Waller", "Outlook for the US and Alaskan economies",
        "Board of Governors of the Federal Reserve System")})
    counts, report, _ = _run_pages(tmp_path, monkeypatch, pages, dry_run=True)
    assert counts.get("dry-run") == 3                     # my, ca, waller
    assert report.source("bis-sitemap").skipped.get("twin_page") is None


def test_same_speaker_same_title_other_event_is_not_a_twin(tmp_path, monkeypatch):
    """Second review I1: same speaker, same title, 13 days from the row's
    bridged page (ECB press conferences, BoJ regional speeches): only the
    description (event, place, delivery date) tells them apart."""
    _storage(tmp_path)
    later = S + "20260812-additional-monetary-policy-tools-reflections-and-new-framework"
    html = _no_pdf_anchor("detail_20260730.html").replace(
        'content="2026-07-30"', 'content="2026-08-12"').replace(
        "Sydney, 29 June 2026", "Melbourne, 10 August 2026")
    pages = _twin_site([later], {later: html})
    counts, report, _ = _run_pages(tmp_path, monkeypatch, pages, dry_run=False)
    assert counts.get("saved") == 3                       # my, ca, the new speech
    assert report.source("bis-sitemap").skipped.get("twin_page") is None
    assert _row(Config(data_dir=tmp_path), LEGACY[0].doc_id)["alt_urls"] == [AU_NEW + ".pdf"]


def test_twin_evidence_wins_over_a_closer_fallback(tmp_path, monkeypatch):
    """Two held rows qualify: r260715a (no page, 1 day away) and r260701f
    (bridged page with the SAME description, 14 days away). The description
    is the stronger evidence (review of #51, 5): twin of r260701f."""
    rows = LEGACY + [_legacy("r260715a", "au", date(2026, 7, 15), LEGACY[0].title)]
    _storage(tmp_path, rows=rows)
    heads = {**HEADS, R + "r260715a.htm": Resp(404)}
    near = S + "20260716-additional-monetary-policy-tools-reflections-and-new-framework"
    html = _no_pdf_anchor("detail_20260730.html").replace(
        'content="2026-07-30"', 'content="2026-07-16"')
    pages = _twin_site([near], {near: html})
    calls = _patch(monkeypatch, pages)
    hf = HeadFetcher(heads)
    monkeypatch.setattr(Fetcher, "head", lambda self, url, allow_redirects=True:
                        hf.head(url, allow_redirects=allow_redirects))
    report = RunReport("central-bank-corpus", "bis-sitemap")
    pipeline.run_bis_sitemap(since=date(2026, 1, 1), dry_run=True,
                             config=Config(data_dir=tmp_path, html_to_pdf=False),
                             report=report, today=date(2026, 12, 10))
    stats = report.source("bis-sitemap")
    sample = stats.skip_samples["twin_page"][0]
    assert near in sample and LEGACY[0].doc_id in sample
    assert stats.skipped.get("legacy_match") is None


def test_other_bank_is_not_a_twin(tmp_path, monkeypatch):
    _storage(tmp_path)
    other = S + "20260705-additional-monetary-policy-tools-reflections-and-new-framework"
    ca_like = _no_pdf_anchor("detail_20260730.html").replace(
        "Reserve Bank of Australia", "Bank of Canada")
    pages = _twin_site([other], {other: ca_like})
    counts, report, _ = _run_pages(tmp_path, monkeypatch, pages, dry_run=True)
    assert counts.get("dry-run") == 3
    assert report.source("bis-sitemap").skipped.get("twin_page") is None


@pytest.mark.parametrize("slug_day", ["20260731", "20260907"])
def test_unbridged_legacy_row_owns_its_drupal_page_without_stamping(tmp_path, monkeypatch,
                                                                    slug_day):
    """r260815z (gb, Bailey, "Growth and regulation", 08-13) cannot be
    bridged (404 here, a wrong redirect in real life). Its Drupal page,
    13 or 25 days away (BIS re-dated by up to a month; second review I2),
    must not become a second row; with no description to check, the match
    is listed (legacy_match) but never stamped."""
    _storage(tmp_path)
    bailey = S + f"{slug_day}-growth-and-regulation"
    pages = _twin_site([bailey], {bailey: _page("Andrew Bailey", "Growth and regulation",
                                                "Bank of England")})
    counts, report, _ = _run_pages(tmp_path, monkeypatch, pages, dry_run=False)
    assert counts.get("saved") == 2                        # my + ca
    stats = report.source("bis-sitemap")
    assert stats.skipped.get("legacy_match") == 1
    assert bailey in stats.skip_samples["legacy_match"][0]
    row = _row(Config(data_dir=tmp_path), LEGACY[2].doc_id)
    assert not row.get("alt_source_urls") and not row.get("alt_urls")


def test_a_close_but_different_title_is_not_owned(tmp_path, monkeypatch):
    """Review finding 4: "The future of money and payments" used to own
    "future-of-banking" (0.67 of the slug words in the title)."""
    _storage(tmp_path)
    other = S + "20260820-growth-and-regulation-europe"
    pages = _twin_site([other], {other: _page("Andrew Bailey",
                                              "Growth and regulation in Europe",
                                              "Bank of England")})
    counts, report, _ = _run_pages(tmp_path, monkeypatch, pages, dry_run=True)
    assert counts.get("dry-run") == 3
    assert report.source("bis-sitemap").skipped.get("twin_page") is None


def test_adapter_c1_path_does_not_remint_bridged_or_twin_speeches(tmp_path, monkeypatch):
    """Review finding 5: a manual `discover --types C1` (no --native-only)
    after a writing bis-sitemap re-minted the AU twin as a new row."""
    _storage(tmp_path)
    pages = _twin_site([AU_TWIN], {AU_TWIN: _no_pdf_anchor("detail_20260730.html")})
    _run_pages(tmp_path, monkeypatch, pages, dry_run=False)
    _patch(monkeypatch, pages)
    import cb_corpus.sources.bis_speeches as bs
    monkeypatch.setattr(bs, "date", type("D", (date,), {
        "today": classmethod(lambda cls: date(2026, 12, 10))}))
    out = pipeline.run(["au"], scope=(DocType.C1,), since=date(2026, 1, 1), dry_run=True,
                       config=Config(data_dir=tmp_path, html_to_pdf=False))
    assert out["au"].get("dry-run", 0) == 0


def test_adapter_c1_path_catches_a_twin_before_any_bis_sitemap_run(tmp_path, monkeypatch):
    _storage(tmp_path)
    near = S + "20260710-additional-monetary-policy-tools-reflections-and-new-framework"
    html = _no_pdf_anchor("detail_20260730.html").replace(
        'content="2026-07-30"', 'content="2026-07-10"')
    pages = _twin_site([near], {near: html})
    del pages[AU_NEW]           # only a node near the legacy date is listed
    page = pages["https://www.bis.org/sitemap.xml"]
    pages["https://www.bis.org/sitemap.xml"] = page.replace(f"<loc>{AU_NEW}</loc>", "")
    _patch(monkeypatch, pages)
    import cb_corpus.sources.bis_speeches as bs
    monkeypatch.setattr(bs, "date", type("D", (date,), {
        "today": classmethod(lambda cls: date(2026, 12, 10))}))
    out = pipeline.run(["au"], scope=(DocType.C1,), since=date(2026, 1, 1), dry_run=True,
                       config=Config(data_dir=tmp_path, html_to_pdf=False))
    assert out["au"].get("dry-run", 0) == 0


def test_speaker_and_title_comparisons():
    from cb_corpus.bis_bridge import same_speaker, same_title
    assert same_speaker("Zhu Hexin", "Hexin Zhu")
    assert same_speaker("Andrew Bailey and Sarah Breeden", "Andrew Bailey")
    assert same_speaker("Amando M Tetangco, Jr", "Amando M Tetangco")
    assert same_speaker("Ale&#353; Michl", "Aleš Michl")
    assert not same_speaker("Michelle W Bowman", "Christopher J Waller")
    assert not same_speaker("", "Andrew Bailey")
    assert not same_title("Opening remarks - conference, day 1",
                          "Opening remarks - conference, day 2", 0.8)
    assert same_title("New landscape of global capital flows and China's high-level "
                      "opening-up", "New landscape of global capital flows and China’s "
                      "high-level opening-up", 0.8)


def test_adapter_c1_path_on_an_unbridged_manifest_does_not_remint_a_redated_speech(
        tmp_path, monkeypatch):
    """Second review I2/finding 5: before any bis-sitemap run, the AU
    speech's Drupal page (re-dated +29 d) used to be saved beside its
    legacy row."""
    _storage(tmp_path)
    pages = _site_pages()
    _patch(monkeypatch, pages)
    import cb_corpus.sources.bis_speeches as bs
    monkeypatch.setattr(bs, "date", type("D", (date,), {
        "today": classmethod(lambda cls: date(2026, 12, 10))}))
    out = pipeline.run(["au"], scope=(DocType.C1,), since=date(2026, 1, 1), dry_run=True,
                       config=Config(data_dir=tmp_path, html_to_pdf=False))
    assert out["au"].get("dry-run", 0) == 0


# -- speeches without a PDF (2026-12-10 backfill: 168 of 249 downloads failed) --------

NL = S + "20260901-everyday-work-inclusion"
NL_TWIN = S + "20260820-everyday-work-inclusion"
NL_HTML = (FIX / "detail_20260901.html").read_text()
EUR_NEW = S + "20260926-digital-EURuro-game-changer-european-merchants"


def _html_site(monkeypatch, pages, fail=()):
    """_patch, but the NL pages are served as HTML and `fail` URLs raise."""
    calls = _patch(monkeypatch, pages)
    inner = Fetcher.get_bytes

    def get_bytes(self, url):
        if url in fail or any(url == f + ".pdf" for f in fail):
            raise RuntimeError("HTTP 404")
        if url in (NL, NL_TWIN):
            calls.append("bytes " + url)
            return pages[url].encode(), "text/html; charset=utf-8"
        return inner(self, url)
    monkeypatch.setattr(Fetcher, "get_bytes", get_bytes)
    return calls


def _sitemap_run(tmp_path, dry_run=False, **cfg_kw):
    report = RunReport("central-bank-corpus", "bis-sitemap")
    cfg = Config(data_dir=tmp_path, html_to_pdf=False, **cfg_kw)
    counts = pipeline.run_bis_sitemap(since=date(2026, 1, 1), dry_run=dry_run, config=cfg,
                                      report=report, today=date(2026, 12, 10))
    return counts, report


def _rows(tmp_path, bank):
    return [r for r in iter_manifest_rows(Config(data_dir=tmp_path))
            if r["source_code"] == bank]


def test_html_speech_is_saved_once(tmp_path, monkeypatch):
    _storage(tmp_path)
    pages = _twin_site([NL], {NL: NL_HTML})
    _html_site(monkeypatch, pages)
    _sitemap_run(tmp_path)
    (row,) = _rows(tmp_path, "nl")
    assert row["document_url"] == row["source_url"] == NL
    assert row["mime_type"] == "text/html" and row["html_path"].endswith(".html")
    # next night: known by its page, nothing fetched
    calls = _html_site(monkeypatch, pages)
    _sitemap_run(tmp_path)
    assert NL not in calls and "bytes " + NL not in calls
    assert len(_rows(tmp_path, "nl")) == 1


def test_html_speech_without_speech_text_is_refused_and_degrades(tmp_path, monkeypatch):
    """TASK-74.1 (supersedes "a failed render keeps the HTML"): with rendering
    on, a speech page is printed from its speech text only; a page without
    it (this fixture has no `article div.text__component`) is a content
    failure, not a row holding the site menu, and the run ends degraded."""
    _storage(tmp_path)
    _html_site(monkeypatch, _twin_site([NL], {NL: NL_HTML}))
    report = RunReport("central-bank-corpus", "bis-sitemap")
    pipeline.run_bis_sitemap(since=date(2026, 1, 1), dry_run=False,
                             config=Config(data_dir=tmp_path), report=report,
                             today=date(2026, 12, 10))
    assert _rows(tmp_path, "nl") == []
    assert report.finish() == 3
    assert any("without speech text" in w for w in report.to_dict().get("warnings", []))


def test_html_speech_with_speech_text_prints_it_and_ends_ok(tmp_path, monkeypatch):
    """TASK-74.1: the page is kept at html_path, the PDF is the local print
    of its speech text only, and the run is clean."""
    _storage(tmp_path)
    text = "<article><div class='text__component'><p>" + "inclusion " * 150 + "</p></div></article>"
    page = NL_HTML.replace("</body>", text + "</body>")
    assert page != NL_HTML
    _html_site(monkeypatch, _twin_site([NL], {NL: page}))
    printed = []

    def fake_local(html, output, **kw):
        printed.append(html)
        output.write_bytes(pdf_body(b"%PDF-1.4 local"))
    monkeypatch.setattr("cb_corpus.storage.render_local_html_to_pdf", fake_local)
    report = RunReport("central-bank-corpus", "bis-sitemap")
    pipeline.run_bis_sitemap(since=date(2026, 1, 1), dry_run=False,
                             config=Config(data_dir=tmp_path), report=report,
                             today=date(2026, 12, 10))
    (row,) = _rows(tmp_path, "nl")
    assert row["mime_type"] == "application/pdf" and row["html_path"].endswith(".html")
    assert len(printed) == 1 and b"inclusion inclusion" in printed[0]
    assert report.finish() == 0


def test_twin_of_an_html_speech_is_stamped_on_its_row(tmp_path, monkeypatch):
    """The first page's doc_id is sha1 of the PAGE, not of a <page>.pdf that
    does not exist; and no dead <twin>.pdf is stamped."""
    _storage(tmp_path)
    _html_site(monkeypatch, _twin_site([NL, NL_TWIN], {NL: NL_HTML, NL_TWIN: NL_HTML}))
    _, report = _sitemap_run(tmp_path)
    (row,) = _rows(tmp_path, "nl")
    assert row["source_url"] == NL and row["alt_source_urls"] == [NL_TWIN]
    assert not any(u.endswith(".pdf") for u in row.get("alt_urls") or [])
    assert report.source("bis-sitemap").skipped["twin_page"] == 1


def test_bridge_reads_a_slug_with_capitals(tmp_path):
    f = HeadFetcher({R + "r260924i.htm": Resp(301, EUR_NEW)})
    assert resolve_legacy(f, R + "r260924i.htm")[:2] == ("resolved", EUR_NEW)
    rec = _legacy("r260924i", "de", date(2026, 9, 24), "Burkhard Balz: The digital "
                  "&#8364;uro - a game changer for European merchants")
    st = _storage(tmp_path, rows=[rec])
    res = bridge(st, f, legacy_rows(st), write=True)
    assert res.counts["resolved"] == 1
    assert _row(st.cfg, rec.doc_id)["alt_source_urls"] == [EUR_NEW]


def test_title_match_ignores_slug_case():
    from cb_corpus.bis_bridge import title_match
    assert title_match(S + "20170407-address-launch-EUR50-banknote",
                       "X: Address - launch of the EUR50 banknote") == 1.0


# -- a mass download failure is loud ---------------------------------------------------

@pytest.mark.parametrize("cfg_kw, rc", [
    ({"bis_min_failed": 1, "bis_max_failed_fraction": 0.4}, 3),   # 1 of 2 = 50 %
    ({"bis_min_failed": 1, "bis_max_failed_fraction": 0.5}, 0),   # not MORE than 50 %
    ({"bis_min_failed": 2, "bis_max_failed_fraction": 0.4}, 0),   # too few to judge
    ({}, 0),
])
def test_mass_download_failure_degrades_the_run(tmp_path, monkeypatch, cfg_kw, rc):
    _storage(tmp_path)
    ca = S + "20261203-canadas-monetary-policy-framework-trusted-anchor-uncertain-waters"
    _html_site(monkeypatch, _site_pages(), fail=(ca,))
    counts, report = _sitemap_run(tmp_path, **cfg_kw)
    assert (counts["saved"], counts["error"]) == (1, 1)
    assert report.finish() == rc


@pytest.mark.parametrize("saved, error, loud", [
    (81, 168, True), (81, 1, False), (0, 4, False), (0, 5, True), (20, 5, False),
    (19, 5, True)])
def test_mass_failure_rule_defaults(saved, error, loud):
    msg = pipeline.mass_failure({"saved": saved, "error": error}, Config())
    assert bool(msg) is loud


@pytest.mark.parametrize("kw", [{"bis_max_failed_fraction": 0}, {"bis_min_failed": 0},
                                {"bis_max_failed_fraction": 1.5}])
def test_mass_failure_config_is_validated(kw):
    with pytest.raises(ValueError, match=next(iter(kw))):
        Config(**kw)


def test_html_twin_of_a_legacy_row_stamps_only_the_page(tmp_path, monkeypatch):
    """No <twin>.pdf exists: stamping it would put a 404 URL in the manifest,
    which save() would later try as a fallback."""
    _storage(tmp_path)
    pages = _twin_site([AU_TWIN], {AU_TWIN: _no_pdf_anchor("detail_20260730.html")})
    _run_pages(tmp_path, monkeypatch, pages, dry_run=False)
    row = _row(Config(data_dir=tmp_path), LEGACY[0].doc_id)
    assert row["alt_source_urls"] == [AU_NEW, AU_TWIN]
    assert row["alt_urls"] == [AU_NEW + ".pdf"]           # the bridge's own, no twin PDF


def test_html_served_for_a_pdf_url_counts_as_a_failed_download(tmp_path, monkeypatch):
    """A wrong PDF URL BIS answers with 200 + an HTML page is refused by the
    content check; it must weigh on the mass-failure rule like a 404."""
    _storage(tmp_path)
    _patch(monkeypatch, _site_pages())
    monkeypatch.setattr(Fetcher, "get_bytes", lambda self, url: (
        b"<html>oops</html>" if url.endswith(".pdf") else b"<html>x</html>",
        "text/html"))
    counts, report = _sitemap_run(tmp_path, bis_min_failed=1)
    assert counts["bad-content"] == 1 and counts["error"] == 1    # my's PDF; ca is HTML
    assert report.finish() == 3
