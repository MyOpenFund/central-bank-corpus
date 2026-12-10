"""R13: BIS speech discovery over the paged Drupal sitemap (2026 site).

BIS replaced its yearly `sitemap_documents_YYYY.xml` with a Drupal "Simple
XML Sitemap" index (`/sitemap.xml` -> `/default/sitemap.xml` -> `?page=N`)
and moved speeches to `/speeches/YYYYMMDD-<slug>`. The old walker found no
year, yielded nothing and recorded nothing (rc 0 for four months). These
tests pin the new walker on real pages saved 2026-12-10
(tests/fixtures/bis/README.md) and the fail-loud rules.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from cb_corpus.config import Config
from cb_corpus.runreport import RunReport, SourceStats
from cb_corpus.sources.bis_speeches import (
    BISSpeechIndex,
    parse_detail_meta,
    parse_sitemap_xml,
    speech_slug_date,
)
from cb_corpus.taxonomy import DocType

FIX = Path(__file__).parent / "fixtures" / "bis"
INDEX = (FIX / "sitemap_index.xml").read_text()
DEFAULT = (FIX / "default_sitemap.xml").read_text()
PAGE = (FIX / "sitemap_page_excerpt.xml").read_text()
NONSPEECH = (FIX / "sitemap_page_nonspeech_excerpt.xml").read_text()
DETAIL_MY = (FIX / "detail_20261208.html").read_text()
DETAIL_AU = (FIX / "detail_20260730.html").read_text()

ROOT = "https://www.bis.org/sitemap.xml"
DEF = "https://www.bis.org/default/sitemap.xml"
S = "https://www.bis.org/speeches/"
MY = S + "20261208-expanding-opportunity-through-islamic-finance"
CA = S + "20261203-canadas-monetary-policy-framework-trusted-anchor-uncertain-waters"
AU = S + "20260730-additional-monetary-policy-tools-reflections-and-new-framework"
US = S + "20260817-outlook-us-and-alaskan-economies"
OLD = S + "20260505-digital-assets-payment-efficiency-and-monetary-policy"
TODAY = date(2026, 12, 10)


def _detail(desc: str, author: str, title: str, pub: str) -> str:
    return (f'<html><head><meta name="description" content="{desc}" />'
            f'<meta name="citation_title" content="{title}" />'
            f'<meta name="citation_author" content="{author}" />'
            f'<meta name="citation_publication_date" content="{pub}" />'
            f'</head><body><div class="hero-publication__buttons"></div>'
            f'</body></html>')


DETAIL_CA = _detail("Remarks by Mr Tiff Macklem, Governor of the Bank of Canada, "
                    "at the Toronto Region Board of Trade, 2 December 2026.",
                    "Tiff Macklem", "Canada's monetary policy framework", "2026-12-03")
DETAIL_US = _detail("Speech by Ms Lisa D Cook, Member of the Board of Governors of the "
                    "Federal Reserve System, at the Alaska Chamber, 13 August 2026.",
                    "Lisa D Cook", "Outlook for the US and Alaskan economies", "2026-08-17")


class FakeFetcher:
    """Exact-URL responder; records every request."""

    def __init__(self, responses: dict, cfg: Config | None = None):
        self.responses = responses
        self.calls: list[str] = []
        self.cfg = cfg or Config()

    def get_text(self, url):
        self.calls.append(url)
        if url not in self.responses:
            raise AssertionError(f"unexpected url {url}")
        val = self.responses[url]
        if isinstance(val, Exception):
            raise val
        return val


def _site(**over) -> dict:
    r = {ROOT: INDEX, DEF: DEFAULT,
         DEF + "?page=1": NONSPEECH, DEF + "?page=2": PAGE.replace(
             "</urlset>", "").split("<url>")[0] + "</urlset>",  # empty urlset
         DEF + "?page=3": NONSPEECH, DEF + "?page=4": PAGE,
         MY: DETAIL_MY, CA: DETAIL_CA, AU: DETAIL_AU, US: DETAIL_US}
    r.update(over)
    return r


def _discover(fetcher, **kw):
    kw.setdefault("today", TODAY)
    stats = kw.pop("stats", SourceStats("bis-sitemap"))
    recs = list(BISSpeechIndex(fetcher).discover(stats=stats, **kw))
    return recs, stats


# -- parsing -------------------------------------------------------------------

def test_parse_sitemap_xml_index_and_urlset():
    children, locs = parse_sitemap_xml(INDEX)
    assert children == [DEF] and locs == []
    children, locs = parse_sitemap_xml(DEFAULT)
    assert children == [DEF + f"?page={n}" for n in (1, 2, 3, 4)] and locs == []
    children, locs = parse_sitemap_xml(PAGE)
    assert children == [] and MY in locs and len(locs) == 6


def test_speech_slug_date_keeps_dated_english_speeches_only():
    assert speech_slug_date(MY) == date(2026, 12, 8)
    assert speech_slug_date("https://www.bis.org/es/speeches/20260128-fulfilling-x") is None
    assert speech_slug_date("https://www.bis.org/speeches/central-bank") is None
    assert speech_slug_date("https://www.bis.org/media-releases/19980902-x") is None
    assert speech_slug_date(S + "20261332-bad-month") is None
    assert speech_slug_date(MY + "?page=2") is None


def test_parse_detail_meta_real_page():
    m = parse_detail_meta(DETAIL_MY, MY)
    assert m.title == "Expanding opportunity through Islamic finance"
    assert m.author == "Abdul Rasheed Ghaffour"
    assert m.publication_date == date(2026, 12, 8)
    assert "Central Bank of Malaysia" in m.description
    assert m.pdf_url == MY + ".pdf"


# Pages saved 2026-12-10 after the first backfill: 168 of 249 `<page>.pdf` were 404.
CHAIN = S + "20260915-central-banks-on-chain"
HTML_ONLY = S + "20260901-everyday-work-inclusion"
ANNEX = S + "20260928-we-are-raising-policy-rate-dampen-inflation"
CAPS = S + ("20260907-speech-launch-a-EUR2-commemorative-circulating-coin-mark-"
            "irelands-presidency-council-european-union")
DETAIL_CHAIN = (FIX / "detail_20260915.html").read_text()
DETAIL_HTML = (FIX / "detail_20260901.html").read_text()
DETAIL_ANNEX = (FIX / "detail_20260928.html").read_text()
DETAIL_CAPS = (FIX / "detail_20260907.html").read_text()


def test_pdf_is_the_page_button_even_under_another_slug():
    assert parse_detail_meta(DETAIL_CHAIN, CHAIN).pdf_url == \
        S + "20260915-central-banks-chain.pdf"


def test_page_without_pdf_button_has_no_pdf():
    m = parse_detail_meta(DETAIL_HTML, HTML_ONLY)
    assert m.pdf_url is None and m.title == "The everyday work of inclusion"


def test_annex_or_related_pdf_is_never_taken():
    assert "introduction-press-conference-september-2026.pdf" in DETAIL_ANNEX
    assert parse_detail_meta(DETAIL_ANNEX, ANNEX).pdf_url is None
    html = DETAIL_CA.replace("</body>", '<a href="/speeches/'
                             '20261201-other-speech.pdf">related</a></body>')
    assert parse_detail_meta(html, CA).pdf_url is None


def _buttons(*hrefs):
    links = "".join(f'<a href="{h}">PDF</a>' for h in hrefs)
    return DETAIL_CA.replace('<div class="hero-publication__buttons"></div>',
                             f'<div class="hero-publication__buttons">{links}</div>')


@pytest.mark.parametrize("href, want", [
    ("/speeches/20261203-x.pdf", S + "20261203-x.pdf"),             # made absolute
    ("/speeches/20261203-x.pdf?v=2#page=1", S + "20261203-x.pdf?v=2"),
    ("https://example.org/x.pdf", None),                            # not BIS
    ("#", None),
])
def test_button_href_is_resolved_and_must_be_a_bis_pdf(href, want):
    assert parse_detail_meta(_buttons(href), CA).pdf_url == want


def test_two_button_pdfs_keep_one_and_list_the_page():
    other, own = "/speeches/20261203-other.pdf", CA + ".pdf"
    assert parse_detail_meta(_buttons(other, own), CA).pdf_url == own
    html = _buttons(other, "/speeches/20261203-third.pdf")
    f = FakeFetcher(_site(**{CA: html}))
    recs, stats = _discover(f, only_banks={"ca"})
    assert recs[0].document_url == S + "20261203-other.pdf"
    assert CA in stats.skip_samples["pdf_ambiguous"][0]


# -- discovery -----------------------------------------------------------------

def test_walk_follows_index_tree_once_and_builds_records():
    f = FakeFetcher(_site())
    recs, stats = _discover(f)
    by_bank = {r.bank_code: r for r in recs}
    assert set(by_bank) == {"my", "ca", "au", "us"}
    my = by_bank["my"]
    assert my.doc_type == DocType.C1
    assert my.title == "Abdul Rasheed Ghaffour: Expanding opportunity through Islamic finance"
    assert my.document_url == MY + ".pdf"
    assert my.source_url == MY
    assert my.date == date(2026, 12, 8) and my.date_precision == "day"
    assert my.provenance == "bis_index" and my.mime_type == "application/pdf"
    # a migrated speech keeps BIS's (new) publication date
    assert by_bank["au"].date == date(2026, 7, 30)
    # each sitemap URL fetched exactly once
    sitemap_calls = [u for u in f.calls if "sitemap" in u]
    assert len(sitemap_calls) == len(set(sitemap_calls)) == 6
    # no /es/ variant, no listing page, no pre-floor speech detail fetched
    assert OLD not in f.calls
    assert not any("/es/" in u or u.endswith("/central-bank") for u in f.calls)
    assert stats.truncated is False and stats.fetch_errors == 0


def test_floor_applies_even_without_since():
    f = FakeFetcher(_site(**{OLD: DETAIL_CA}))
    recs, _ = _discover(f, since=None)
    assert OLD not in f.calls
    assert all(r.date >= date(2026, 6, 1) for r in recs)


def test_floor_is_configurable():
    cfg = Config(bis_drupal_floor=date(2026, 5, 1))
    f = FakeFetcher(_site(**{OLD: DETAIL_CA}), cfg=cfg)
    _discover(f)
    assert OLD in f.calls


def test_since_until_window_on_slug_date():
    f = FakeFetcher(_site())
    recs, _ = _discover(f, since=date(2026, 12, 1), until=date(2026, 12, 5))
    assert [r.bank_code for r in recs] == ["ca"]
    assert MY not in f.calls and AU not in f.calls


def test_skip_hooks_short_circuit_detail_fetch():
    f = FakeFetcher(_site())
    recs, _ = _discover(f, skip_url=lambda u: u == MY + ".pdf",
                        skip_source_url=lambda u: u == AU)
    assert MY not in f.calls and AU not in f.calls
    assert {r.bank_code for r in recs} == {"ca", "us"}


def test_skip_before_guard_drops_overlap_speeches():
    f = FakeFetcher(_site())
    recs, _ = _discover(f, skip_before=date(2026, 9, 1))
    assert {r.bank_code for r in recs} == {"my", "ca"}
    assert AU not in f.calls and US not in f.calls


def test_only_banks_and_max_per_year():
    f = FakeFetcher(_site())
    recs, _ = _discover(f, only_banks={"my"})
    assert [r.bank_code for r in recs] == ["my"]
    f = FakeFetcher(_site())
    recs, _ = _discover(f, max_per_year=1)
    assert len(recs) == 1


def test_max_per_year_counts_only_speeches_examined():
    """Known speeches skipped before the detail fetch do not use the cap."""
    f = FakeFetcher(_site())
    recs, _ = _discover(f, max_per_year=1, skip_url=lambda u: u == MY + ".pdf")
    assert [r.bank_code for r in recs] == ["ca"]


def test_speech_of_no_known_bank_is_counted_not_silent():
    bis_own = _detail("Speech by Mr Pablo Hernandez de Cos, General Manager of the BIS, "
                      "at X", "Pablo Hernandez de Cos", "BIS speech", "2026-12-03")
    f = FakeFetcher(_site(**{CA: bis_own}))
    recs, stats = _discover(f)
    assert "ca" not in {r.bank_code for r in recs}
    assert stats.skipped.get("no_bank") == 1 and CA in stats.skip_samples["no_bank"][0]


def test_dead_detail_page_is_a_fetch_error_not_truncated():
    f = FakeFetcher(_site(**{CA: RuntimeError("GET failed (HTTP 500)")}))
    recs, stats = _discover(f)
    assert {r.bank_code for r in recs} == {"my", "au", "us"}
    assert stats.fetch_errors == 1 and stats.truncated is False


def _with_pages(**pages):
    """_site() whose last sitemap page also lists `pages`."""
    blocks = "".join(f"<url><loc>{u}</loc></url>" for u in pages)
    return _site(**{DEF + "?page=4": PAGE.replace("</urlset>", blocks + "</urlset>"),
                    **pages})


def test_html_only_speech_is_recorded_as_its_page():
    recs, stats = _discover(FakeFetcher(_with_pages(**{HTML_ONLY: DETAIL_HTML})),
                            only_banks={"nl"})
    (r,) = recs
    assert r.document_url == r.source_url == HTML_ONLY
    assert r.mime_type == "text/html" and r.date == date(2026, 9, 1)
    assert r.title == "Olaf Sleijpen: The everyday work of inclusion"
    assert stats.fetch_errors == 0 and not stats.skipped.get("pdf_ambiguous")


def test_known_html_speech_is_not_fetched_again():
    f = FakeFetcher(_with_pages(**{HTML_ONLY: DETAIL_HTML}))
    _discover(f, skip_source_url=lambda u: u == HTML_ONLY)
    assert HTML_ONLY not in f.calls


def test_slug_with_capitals_is_walked():
    """BIS writes EUR/PS for the currency signs; the page was dropped silently."""
    assert speech_slug_date(CAPS) == date(2026, 9, 7)
    recs, _ = _discover(FakeFetcher(_with_pages(**{CAPS: DETAIL_CAPS})), only_banks={"ie"})
    assert [r.source_url for r in recs] == [CAPS]


# -- fail loud (scope a) -------------------------------------------------------

def test_dead_or_cut_page_is_truncated_and_walk_continues():
    f = FakeFetcher(_site(**{DEF + "?page=1": RuntimeError("transfer closed")}))
    recs, stats = _discover(f)
    assert stats.truncated is True
    assert any("page=1" in s for s in stats.error_samples)
    assert {r.bank_code for r in recs} == {"my", "ca", "au", "us"}


def test_page_cut_without_error_is_truncated():
    """Review finding 7: a 200 whose body was cut (proxy/CDN) parses to a
    few URLs and used to pass as a clean page."""
    cut = PAGE[: PAGE.index(US) + 40]
    assert "</urlset>" not in cut
    f = FakeFetcher(_site(**{DEF + "?page=4": cut}))
    recs, stats = _discover(f)
    assert stats.truncated is True
    assert any("page=4" in s and "cut" in s for s in stats.error_samples)
    assert recs                         # what was parsed is still used


def test_trailing_comment_after_closing_tag_is_not_a_cut():
    """Second review M3: generator or cache comments after </urlset>."""
    commented = PAGE.rstrip() + "\n<!-- " + "x" * 120 + " -->\n<!-- cache: hit -->\n"
    f = FakeFetcher(_site(**{DEF + "?page=4": commented}))
    _, stats = _discover(f)
    assert stats.truncated is False


def test_dead_index_is_truncated():
    f = FakeFetcher({ROOT: RuntimeError("index down")})
    recs, stats = _discover(f)
    assert recs == [] and stats.truncated is True


def test_old_layout_index_reaches_no_page_and_is_truncated():
    """The exact 2026-08 failure: an index whose entries the walker cannot use."""
    old = ('<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
           '</sitemapindex>')
    f = FakeFetcher({ROOT: old})
    recs, stats = _discover(f)
    assert recs == [] and stats.truncated is True
    assert any("no sitemap page" in s for s in stats.error_samples)


def test_zero_speech_entries_is_truncated():
    f = FakeFetcher(_site(**{DEF + "?page=4": NONSPEECH}))
    recs, stats = _discover(f)
    assert recs == [] and stats.truncated is True
    assert any("0 speech entries" in s for s in stats.error_samples)


def test_stale_newest_speech_is_truncated():
    f = FakeFetcher(_site())
    recs, stats = _discover(f, today=date(2027, 1, 20))   # newest 2026-12-08: 43 d
    assert stats.truncated is True
    assert any("newest speech is 2026-12-08" in s for s in stats.error_samples)
    assert recs  # still yields what it found


def test_fresh_days_is_configurable():
    f = FakeFetcher(_site(), cfg=Config(bis_fresh_days=60))
    _, stats = _discover(f, today=date(2027, 1, 20))
    assert stats.truncated is False


def test_freshness_judged_on_whole_sitemap_not_on_window():
    """A run windowed on an old year must not flag a live sitemap as stale."""
    f = FakeFetcher(_site())
    _, stats = _discover(f, since=date(2026, 6, 1), until=date(2026, 6, 30))
    assert stats.truncated is False


def test_truncation_makes_the_run_degraded_even_with_new_docs():
    report = RunReport("central-bank-corpus", "bis-sitemap")
    stats = report.source("bis-sitemap")
    f = FakeFetcher(_site(**{DEF + "?page=1": RuntimeError("cut")}))
    _discover(f, stats=stats)
    stats.docs_new = 4
    assert report.finish() == 3


def test_without_stats_a_dead_index_raises():
    f = FakeFetcher({ROOT: ConnectionError("index down")})
    with pytest.raises(ConnectionError):
        list(BISSpeechIndex(f).discover(today=TODAY))


def test_without_stats_zero_speeches_raises():
    f = FakeFetcher(_site(**{DEF + "?page=4": NONSPEECH}))
    with pytest.raises(RuntimeError, match="0 speech entries"):
        list(BISSpeechIndex(f).discover(today=TODAY))


# -- adapter path (manual `discover` without --native-only) ---------------------

def test_adapter_c1_passes_the_pipeline_skip_hook():
    from cb_corpus.adapters.base import get_adapter
    adapter = get_adapter("gb", FakeFetcher({}))
    seen = {}

    def fake_discover(**kw):
        seen.update(kw)
        return iter(())
    adapter._bis.discover = fake_discover
    hook = lambda u: True  # noqa: E731
    adapter._skip_known_url = hook
    src_hook = lambda u: False  # noqa: E731
    twin_hook = lambda *a: None  # noqa: E731
    adapter._skip_known_source_url = src_hook
    adapter._bis_twin_of = twin_hook
    list(adapter.discover(DocType.C1, since=date(2026, 1, 1)))
    assert seen["skip_url"] is hook and seen["only_banks"] == {"gb"}
    assert seen["skip_source_url"] is src_hook and seen["twin_of"] is twin_hook
