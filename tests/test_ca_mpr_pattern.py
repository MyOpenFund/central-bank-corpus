"""Bank of Canada E1: only Monetary Policy Reports, never their index pages (TASK-78).

The sitemap pattern `/publications/mpr/.*` is searched, not anchored: it also
took `/publications/mpr/` (the index), `/content_type/publications/mpr/` (a
listing) and `/publications/mpr/qualitative-research-on-the-mpr/` (a landing
page). Those three pages carry no date and are not documents; they were the
three undated ca E1 rows of the manifest. Every real report lives under
`/publications/mpr/mpr-<YYYY>-<MM>`, the rule `dates.BOC_MPR_REPORT_URL` uses
to give a report its kind: discovery and dating must agree.
"""
from __future__ import annotations

from cb_corpus.adapters.base import get_adapter
from cb_corpus.taxonomy import DocType

BOC = "https://www.bankofcanada.ca"
SITEMAP = f"{BOC}/wp-sitemap.xml"
GOOD = [f"{BOC}/publications/mpr/mpr-2016-04/",
        f"{BOC}/publications/mpr/mpr-2026-10-28/",
        f"{BOC}/publications/mpr/mpr-2026-10-28/in-focus-6/"]
BAD = [f"{BOC}/publications/mpr/",
       f"{BOC}/content_type/publications/mpr/",
       f"{BOC}/publications/mpr/qualitative-research-on-the-mpr/",
       f"{BOC}/publications/mpr/mpr-archive/",
       f"{BOC}/publications/mpr/mpr-2027-highlights/",
       f"{BOC}/content_type/publications/mpr/mpr-2026-10-28/"]


class Fetcher:
    def get_text(self, url, *a, **k):
        assert url == SITEMAP, url
        locs = "".join(f"<url><loc>{u}</loc></url>" for u in GOOD + BAD)
        return ('<?xml version="1.0"?><urlset '
                'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + locs + "</urlset>")


def test_e1_takes_reports_and_skips_index_pages():
    ad = get_adapter("ca", Fetcher())
    urls = [r.document_url for r in ad.discover(DocType.E1, native_only=True)]
    assert urls == GOOD


def test_discovery_and_dating_agree_on_what_a_report_is():
    import re
    from cb_corpus.dates import BOC_MPR_REPORT_URL
    for url in GOOD + BAD:
        if "/content_type/" in url:
            continue        # dating reads stored rows only; discovery keeps it out
        took = any(u == url for u in GOOD)
        assert bool(re.search(BOC_MPR_REPORT_URL, url)) == took, url
