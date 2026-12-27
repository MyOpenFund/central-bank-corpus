"""Wayback CDX queries carry the target URL percent-encoded (issue #24).

The target used to be interpolated raw: a Bank of England media URL
(`...pdf?la=en&hash=...`) split into extra top-level CDX parameters at its
`&`, a `#toc3` fragment truncated the request, and the call sites' blanket
`except` turned the garbled query into a silent "not archived". These tests
inspect the query string ACTUALLY sent and parse it back: the `url` parameter
must round-trip to the exact target and no part of it may leak into another
parameter. No network: the fetcher records queries and returns canned JSON.
"""
from __future__ import annotations

import json
from urllib.parse import parse_qs, urldefrag, urlsplit

import pytest

from cb_corpus.sources.wayback import (CDX, cdx_pdfs, first_capture, latest_capture,
                                       wayback_for_url)


class _Rec:
    def __init__(self, rows):
        self.rows = rows
        self.queries: list[str] = []

    def get_text(self, url, *a, **kw):
        self.queries.append(url)
        return json.dumps(self.rows)


TARGETS = [
    "https://www.bankofengland.co.uk/-/media/boe/files/working-paper/2019/x.pdf"
    "?la=en&hash=0A1B2C3D",
    "https://www.ecb.europa.eu/pub/pdf/other/ecb.report.en.pdf#toc3",
    "https://x.example/get?id=12&lang=en",
    "https://x.example/100%25 sure/a b.pdf",
    "x.example/path with space/r&d.pdf",          # wp-dates sends scheme-less URLs
]


def _params(q: str) -> dict[str, list[str]]:
    parts = urlsplit(q)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == CDX
    assert "#" not in q and " " not in q
    return parse_qs(parts.query, keep_blank_values=True)


@pytest.mark.parametrize("target", TARGETS)
def test_first_capture_sends_the_exact_target(target):
    f = _Rec([["timestamp"], ["20190101000000"]])
    assert first_capture(f, target) == "20190101000000"
    p = _params(f.queries[0])
    assert p["url"] == [urldefrag(target).url]      # fragment never sent
    assert set(p) == {"url", "filter", "output", "fl", "limit"}
    assert p["limit"] == ["1"] and p["filter"] == ["statuscode:200"]


@pytest.mark.parametrize("target", TARGETS)
def test_latest_capture_sends_the_exact_target(target):
    f = _Rec([["timestamp"], ["20230515000000"]])
    assert latest_capture(f, target) == "20230515000000"
    p = _params(f.queries[0])
    assert p["url"] == [urldefrag(target).url]      # fragment never sent
    assert set(p) == {"url", "filter", "output", "fl", "limit"}
    assert p["filter"] == ["statuscode:200", "mimetype:application/pdf"]
    assert "matchType" not in p


@pytest.mark.parametrize("target", TARGETS)
def test_cdx_pdfs_sends_the_exact_prefix_as_a_parameter(target):
    f = _Rec([["original", "timestamp"], [target, "2017"]])
    assert cdx_pdfs(f, target, mimetype="text/html") == [(target, "2017")]
    p = _params(f.queries[0])
    assert p["url"] == [urldefrag(target).url]      # fragment never sent
    assert p["matchType"] == ["prefix"]
    assert p["filter"] == ["statuscode:200", "mimetype:text/html"]
    assert p["collapse"] == ["urlkey"]
    assert "*" not in f.queries[0]


def test_ampersand_no_longer_splits_into_a_stray_parameter():
    """The issue's repro: `hash` must not become a CDX parameter."""
    f = _Rec([["timestamp"]])
    latest_capture(f, TARGETS[0])
    q = f.queries[0]
    assert "&hash=" not in q and "&la=" not in q
    assert "url=https%3A%2F%2Fwww.bankofengland.co.uk%2F" in q


def test_wayback_for_url_keeps_the_original_url_in_the_raw_snapshot():
    """Only the CDX query is encoded; the raw-snapshot URL Storage downloads
    embeds the original URL as Wayback expects it."""
    f = _Rec([["timestamp"], ["20170811213710"]])
    assert wayback_for_url(f, TARGETS[0]) == (
        "https://web.archive.org/web/20170811213710id_/" + TARGETS[0])


def test_fragment_is_stripped_from_the_cdx_target_only():
    """A fragment is client-side: archive.org indexes the URL without it, so
    `#toc3` would only make the exact-URL match miss. It is dropped from the
    CDX query (a `#` or `%23` never reaches it); the raw-snapshot URL keeps the
    original as given."""
    target = "https://www.ecb.europa.eu/pub/pdf/other/ecb.report.en.pdf#toc3"
    for fn in (first_capture, latest_capture):
        f = _Rec([["timestamp"], ["20200101000000"]])
        fn(f, target)
        q = f.queries[0]
        assert "toc3" not in q and "%23" not in q
        assert _params(q)["url"] == ["https://www.ecb.europa.eu/pub/pdf/other/ecb.report.en.pdf"]
    f = _Rec([["original", "timestamp"]])
    cdx_pdfs(f, "https://x.example/dir/#frag")
    assert _params(f.queries[0])["url"] == ["https://x.example/dir/"]
    f = _Rec([["timestamp"], ["20200101000000"]])
    assert wayback_for_url(f, target).endswith("id_/" + target)


# -- TASK-175: oldest captures and the raising prefix index -------------------------

class _CdxFake:
    def __init__(self, answers):
        self.answers = answers           # target url (or prefix) -> rows | Exception | str
        self.calls = []

    def get_text(self, url):
        from urllib.parse import parse_qs, urlsplit
        self.calls.append(url)
        target = parse_qs(urlsplit(url).query)["url"][0]
        ans = self.answers.get(target, [])
        if isinstance(ans, Exception):
            raise ans
        return ans if isinstance(ans, str) else __import__("json").dumps(ans)


def test_oldest_first_keeps_earliest_per_digest_and_caps():
    from cb_corpus.sources.wayback import pdf_captures_oldest
    t = "https://www.federalreserve.gov/pubs/feds/2005/200533/200533pap.pdf"
    f = _CdxFake({t: [["timestamp", "digest"], ["20160101000000", "A"],
                      ["20130101000000", "A"], ["20190101000000", "C"],
                      ["20140101000000", "B"]]})
    assert pdf_captures_oldest(f, t, max_captures=2) == [
        ("20130101000000", "A"), ("20140101000000", "B")]
    assert pdf_captures_oldest(f, t, max_captures=10) == [
        ("20130101000000", "A"), ("20140101000000", "B"), ("20190101000000", "C")]


def test_oldest_zero_captures_is_empty_list():
    from cb_corpus.sources.wayback import pdf_captures_oldest
    assert pdf_captures_oldest(_CdxFake({}), "https://x/a.pdf", max_captures=3) == []


def test_oldest_cdx_error_raises_unavailable():
    from cb_corpus.sources.wayback import CdxUnavailable, pdf_captures_oldest
    f = _CdxFake({"https://x/a.pdf": RuntimeError("blocked")})
    with pytest.raises(CdxUnavailable):
        pdf_captures_oldest(f, "https://x/a.pdf", max_captures=3)


def test_oldest_cdx_html_page_raises_unavailable():
    """archive.org answers its "Temporarily Offline" HTML page with a 200:
    that is not "no capture"."""
    from cb_corpus.sources.wayback import CdxUnavailable, pdf_captures_oldest
    f = _CdxFake({"https://x/a.pdf": "<html><title>Internet Archive: Temporarily Offline"})
    with pytest.raises(CdxUnavailable):
        pdf_captures_oldest(f, "https://x/a.pdf", max_captures=3)


def test_prefix_index_rows_and_errors():
    from cb_corpus.sources.wayback import CdxUnavailable, pdf_prefix_index
    p = "www.bankofcanada.ca/wp-content/uploads/"
    f = _CdxFake({p: [["original", "timestamp", "digest"],
                      ["http://www.bankofcanada.ca/wp-content/uploads/2010/02/wp03-34.pdf",
                       "20131002152924", "D1"]]})
    assert pdf_prefix_index(f, p, mime="application/pdf") == [
        ("http://www.bankofcanada.ca/wp-content/uploads/2010/02/wp03-34.pdf",
         "20131002152924", "D1")]
    from urllib.parse import parse_qs, urlsplit
    q = parse_qs(urlsplit(f.calls[0]).query)
    assert q["matchType"] == ["prefix"]
    with pytest.raises(CdxUnavailable):
        pdf_prefix_index(_CdxFake({p: RuntimeError("down")}), p, mime="application/pdf")
