"""R13 follow-ups from the Fable review of #50 (I1-I3).

I1  a page whose PDF button blocks are gone (markup change) must not be
    saved as an HTML speech for good: it is a detail parse failure;
    button hrefs on `bis.org` / `http://` are normalised.
I2  detail-page failures count in the bis-sitemap mass-failure rule.
I3  a held speech whose page cannot be read back (renamed/re-dated, old
    page dead) still owns a same-bank, same-speaker, same-title page
    within Config.bis_twin_days: listed (`held_match`), never stamped.
"""
from __future__ import annotations

from datetime import date

import pytest

from cb_corpus import pipeline
from cb_corpus.config import Config
from cb_corpus.http import Fetcher
from cb_corpus.runreport import RunReport, SourceStats
from cb_corpus.sources.bis_speeches import BISSpeechIndex, parse_detail_meta
from tests.test_bis_bridge import (NL, NL_HTML, S, _html_site, _rows, _sitemap_run,
                                   _storage, _twin_site)
from tests.test_bis_drupal import CA, DETAIL_CA, MY, TODAY, FakeFetcher, _site


def _no_blocks(html: str) -> str:
    """The page as it would look after a markup change: no button block."""
    return (html.replace("hero-publication__buttons", "hero-x")
                .replace("publication-body__buttons", "body-x"))


# -- I1 -------------------------------------------------------------------------

def test_parse_reports_whether_button_blocks_exist():
    assert parse_detail_meta(DETAIL_CA, CA).buttons_found is True
    assert parse_detail_meta(NL_HTML, NL).buttons_found is True       # HTML-only page
    assert parse_detail_meta(_no_blocks(NL_HTML), NL).buttons_found is False


def test_page_without_button_blocks_is_a_parse_failure_not_an_html_speech():
    f = FakeFetcher(_site(**{CA: _no_blocks(DETAIL_CA)}))
    stats = SourceStats("bis-sitemap")
    idx = BISSpeechIndex(f)
    recs = list(idx.discover(stats=stats, today=TODAY))
    assert "ca" not in {r.bank_code for r in recs}
    assert any("no PDF button block" in s for s in stats.error_samples)
    assert stats.truncated is True              # steady and loud: rc 3 every night


@pytest.mark.parametrize("href", [
    "https://bis.org/speeches/20261203-x.pdf",
    "http://www.bis.org/speeches/20261203-x.pdf",
    "HTTPS://WWW.BIS.ORG/speeches/20261203-x.pdf",
])
def test_button_pdf_on_bis_host_spellings_is_normalised(href):
    html = DETAIL_CA.replace(
        '<div class="hero-publication__buttons"></div>',
        f'<div class="hero-publication__buttons"><a href="{href}">PDF</a></div>')
    assert parse_detail_meta(html, CA).pdf_url == S + "20261203-x.pdf"


# -- I2 -------------------------------------------------------------------------

def test_mass_failure_counts_detail_failures():
    cfg = Config()
    assert pipeline.mass_failure({"saved": 2}, cfg, detail_failures=40)
    assert pipeline.mass_failure({"saved": 81}, cfg, detail_failures=1) is None
    assert pipeline.mass_failure({"saved": 20}, cfg, detail_failures=4) is None


def test_many_dead_detail_pages_make_the_run_degraded(tmp_path, monkeypatch):
    _storage(tmp_path)
    pages = _twin_site([], {})
    dead = [S + f"202611{d:02d}-dead-speech-{d}" for d in range(1, 9)]
    page = pages["https://www.bis.org/sitemap.xml"]
    pages["https://www.bis.org/sitemap.xml"] = page.replace(
        "</urlset>", "".join(f"<url><loc>{u}</loc></url>" for u in dead) + "</urlset>")
    _html_site(monkeypatch, pages)
    inner = Fetcher.get_text

    def get_text(self, url):
        if url in dead:
            raise RuntimeError("GET failed (HTTP 500)")
        return inner(self, url)
    monkeypatch.setattr(Fetcher, "get_text", get_text)
    counts, report = _sitemap_run(tmp_path)
    assert counts.get("saved") == 2                      # my + ca still saved
    assert report.finish() == 3


# -- I3 -------------------------------------------------------------------------

def test_renamed_html_speech_with_a_dead_old_page_is_not_saved_twice(tmp_path, monkeypatch):
    _storage(tmp_path)
    pages = _twin_site([NL], {NL: NL_HTML})
    _html_site(monkeypatch, pages)
    _sitemap_run(tmp_path)
    assert len(_rows(tmp_path, "nl")) == 1
    renamed = S + "20260902-the-everyday-work-inclusion"
    pages2 = _twin_site([renamed], {renamed: NL_HTML})        # old NL page gone
    pages2.pop(NL, None)
    _html_site(monkeypatch, pages2)
    inner = Fetcher.get_text

    def get_text(self, url):
        if url == NL:
            raise _http_error(404)
        return inner(self, url)
    monkeypatch.setattr(Fetcher, "get_text", get_text)
    _, report = _sitemap_run(tmp_path)
    assert len(_rows(tmp_path, "nl")) == 1
    stats = report.source("bis-sitemap")
    assert stats.skipped.get("held_match") == 1
    assert renamed in stats.skip_samples["held_match"][0]
    (row,) = _rows(tmp_path, "nl")
    assert renamed not in (row.get("alt_source_urls") or [])   # listed, not stamped


def test_held_match_needs_the_same_speaker(tmp_path, monkeypatch):
    _storage(tmp_path)
    pages = _twin_site([NL], {NL: NL_HTML})
    _html_site(monkeypatch, pages)
    _sitemap_run(tmp_path)
    other = S + "20260903-everyday-work-inclusion-other"
    meta = parse_detail_meta(NL_HTML, NL)
    html = NL_HTML.replace(f'content="{meta.author}"', 'content="Someone Else"')
    pages2 = _twin_site([other], {other: html})
    _html_site(monkeypatch, pages2)
    inner = Fetcher.get_text

    def get_text(self, url):
        if url == NL:
            raise RuntimeError("GET failed (HTTP 404)")
        return inner(self, url)
    monkeypatch.setattr(Fetcher, "get_text", get_text)
    _sitemap_run(tmp_path)
    assert len(_rows(tmp_path, "nl")) == 2


# -- second review of #51 ---------------------------------------------------------

def _pdf_button(href, label="PDF (5 Pages)", tag="a"):
    attr = f'href="{href}"' if tag == "a" else ""
    return DETAIL_CA.replace(
        '<div class="hero-publication__buttons"></div>',
        f'<div class="hero-publication__buttons"><{tag} {attr} aria-label="{label}">'
        f'{label}</{tag}></div>')


@pytest.mark.parametrize("html", [
    _pdf_button("/media/1234/download"),
    _pdf_button("https://cdn.bis.org/s/x.pdf"),
    _pdf_button("", tag="button"),
])
def test_pdf_labelled_button_without_a_usable_pdf_is_a_parse_failure(html):
    """Review of #51, 2: a PDF button that changed shape must not leave a
    silent HTML speech."""
    assert parse_detail_meta(html, CA).pdf_unreadable is True
    f = FakeFetcher(_site(**{CA: html}))
    stats = SourceStats("bis-sitemap")
    recs = list(BISSpeechIndex(f).discover(stats=stats, today=TODAY))
    assert "ca" not in {r.bank_code for r in recs}
    assert stats.truncated is True


@pytest.mark.parametrize("label", ["Download PDF", "Full text (PDF)", "pdf"])
def test_pdf_anywhere_in_the_button_label_counts(label):
    html = _pdf_button("/media/1234/download", label=label)
    assert parse_detail_meta(html, CA).pdf_unreadable is True


def test_share_buttons_are_not_pdf_buttons():
    assert parse_detail_meta(NL_HTML, NL).pdf_unreadable is False
    assert parse_detail_meta(NL_HTML, NL).pdf_url is None


def test_page_pdf_linked_anyway_needs_no_button_block():
    html = _no_blocks(DETAIL_CA).replace(
        "</body>", f'<a href="{CA}.pdf">download</a></body>')
    f = FakeFetcher(_site(**{CA: html}))
    stats = SourceStats("bis-sitemap")
    recs = list(BISSpeechIndex(f).discover(stats=stats, today=TODAY))
    assert [r.document_url for r in recs if r.bank_code == "ca"] == [CA + ".pdf"]
    assert stats.truncated is False


def test_mass_failure_has_two_rates():
    """Pages: failures over pages examined (5 of 65 is fine, 20 of 65 is
    not). Downloads: failures over downloads tried, never diluted by the
    ~91 no_bank pages re-read every night (re-review of #51, I1)."""
    cfg = Config()
    assert pipeline.mass_failure({"saved": 2}, cfg, detail_failures=5, examined=65) is None
    assert pipeline.mass_failure({"saved": 2}, cfg, detail_failures=20, examined=65)
    assert pipeline.mass_failure({"saved": 1, "error": 8}, cfg, 0, examined=100)
    assert pipeline.mass_failure({"saved": 75, "error": 25}, cfg, 0, examined=100)
    assert pipeline.mass_failure({"saved": 81, "error": 1}, cfg, 0, examined=172) is None


def _saved_nl_then(tmp_path, monkeypatch, new_url, html, held_error):
    _storage(tmp_path)
    pages = _twin_site([NL], {NL: NL_HTML})
    _html_site(monkeypatch, pages)
    _sitemap_run(tmp_path)
    pages2 = _twin_site([new_url], {new_url: html})
    pages2.pop(NL, None)
    _html_site(monkeypatch, pages2)
    inner = Fetcher.get_text

    def get_text(self, url):
        if url == NL:
            raise held_error
        return inner(self, url)
    monkeypatch.setattr(Fetcher, "get_text", get_text)
    return _sitemap_run(tmp_path)


def _http_error(code):
    import requests
    resp = requests.Response()
    resp.status_code = code
    try:
        raise requests.HTTPError(response=resp)
    except requests.HTTPError as inner:
        try:
            raise RuntimeError(f"GET failed (HTTP {code})") from inner
        except RuntimeError as exc:
            return exc


def test_transient_held_page_defers_instead_of_dropping(tmp_path, monkeypatch):
    """Review of #51, 1: a held page failing tonight (503) must not turn a
    new same-title speech into a held_match; the page is left for the next
    run, loudly."""
    renamed = S + "20260902-the-everyday-work-inclusion"
    _, report = _saved_nl_then(tmp_path, monkeypatch, renamed, NL_HTML, _http_error(503))
    stats = report.source("bis-sitemap")
    assert stats.skipped.get("held_match") is None
    assert any("decided next run" in s for s in stats.error_samples)
    assert stats.truncated is True        # red every night it lasts, never quiet
    assert len(_rows(tmp_path, "nl")) == 1


def test_dead_held_page_gives_held_match(tmp_path, monkeypatch):
    renamed = S + "20260902-the-everyday-work-inclusion"
    _, report = _saved_nl_then(tmp_path, monkeypatch, renamed, NL_HTML, _http_error(404))
    assert report.source("bis-sitemap").skipped.get("held_match") == 1
    assert len(_rows(tmp_path, "nl")) == 1


@pytest.mark.parametrize("day, rows", [("20261001", 1), ("20261002", 2)])
def test_held_fallback_window_boundary(tmp_path, monkeypatch, day, rows):
    """NL is dated 2026-09-01 (slug); 30 days later is still its page, 31 is not."""
    renamed = S + f"{day}-the-everyday-work-inclusion"
    html = NL_HTML.replace('content="2026-09-01"', f'content="{day[:4]}-{day[4:6]}-{day[6:]}"')
    _saved_nl_then(tmp_path, monkeypatch, renamed, html, _http_error(404))
    assert len(_rows(tmp_path, "nl")) == rows
