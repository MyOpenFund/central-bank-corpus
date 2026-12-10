"""BIS discovery isolates fetch failures instead of aborting (Drupal sitemap,
chantier R13; the yearly-sitemap version of these guarantees until 2026-12)."""
from datetime import date

from cb_corpus.runreport import SourceStats
from cb_corpus.sources.bis_speeches import BISSpeechIndex

TODAY = date(2026, 12, 10)


class FakeFetcher:
    """Exact-URL responder: text or an Exception to raise."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def get_text(self, url):
        self.calls.append(url)
        val = self.responses.get(url)
        if val is None:
            raise AssertionError(f"unexpected url {url}")
        if isinstance(val, Exception):
            raise val
        return val


ROOT = "https://www.bis.org/sitemap.xml"
P1 = "https://www.bis.org/default/sitemap.xml?page=1"
P2 = "https://www.bis.org/default/sitemap.xml?page=2"
INDEX_XML = ('<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
             f'<sitemap><loc>{P1}</loc></sitemap><sitemap><loc>{P2}</loc></sitemap>'
             '</sitemapindex>')
PAGE2 = ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>'
         'https://www.bis.org/speeches/20261208-x</loc></url></urlset>')
DETAIL = ('<meta name="citation_title" content="X">'
          '<meta name="description" content="Speech by Y, Governor of the Bank of England">'
          '<div class="hero-publication__buttons"></div>')


def test_dead_page_is_isolated_and_recorded():
    fetcher = FakeFetcher({ROOT: INDEX_XML, P1: ConnectionError("boom page 1"),
                           P2: PAGE2, "https://www.bis.org/speeches/20261208-x": DETAIL})
    stats = SourceStats("bis-sitemap")
    recs = list(BISSpeechIndex(fetcher).discover(stats=stats, today=TODAY))
    assert [r.bank_code for r in recs] == ["gb"]   # page 2 still walked
    assert stats.truncated is True
    assert stats.fetch_errors == 1
    assert "page=1" in stats.error_samples[0]
    assert fetcher.calls.index(P1) < fetcher.calls.index(P2)


def test_dead_index_records_truncated_instead_of_raising():
    fetcher = FakeFetcher({ROOT: ConnectionError("index down")})
    stats = SourceStats("bis-sitemap")
    assert list(BISSpeechIndex(fetcher).discover(stats=stats, today=TODAY)) == []
    assert stats.truncated is True


def test_without_stats_behavior_is_unchanged():
    fetcher = FakeFetcher({ROOT: ConnectionError("index down")})
    try:
        list(BISSpeechIndex(fetcher).discover(today=TODAY))
        raised = False
    except ConnectionError:
        raised = True
    assert raised
