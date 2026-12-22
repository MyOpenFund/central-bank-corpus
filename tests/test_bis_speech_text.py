"""TASK-74.1: an HTML-only BIS speech is stored as its text, not the site page.

The fixture is a real page (see tests/fixtures/bis/README.md): menu, authors
box and related links around one `article div.text__component`.
"""
from __future__ import annotations

import pytest

from cb_corpus.config import Config
from cb_corpus.sources.bis_speech_text import (MARKER, SpeechTextMissing,
                                               is_bis_speech_page,
                                               is_speech_text_document,
                                               speech_text_document)
from tests.conftest import FIXTURES

PAGE = (FIXTURES / "bis" / "speech_page_footnotes.html").read_bytes()
SEL = "article div.text__component"


def _doc(page: bytes = PAGE, min_words: int = 100) -> str:
    return speech_text_document(page, title="Michelle W Bowman: Supervisory modernisation",
                                date_text="2026-10-19", selector=SEL,
                                min_words=min_words).decode("utf-8")


def _page(body: str) -> bytes:
    return (f"<html><head><title>t</title></head><body><nav>Careers at the BIS</nav>"
            f"<article><div class='text__component'>{body}</div></article></body></html>"
            ).encode()


def test_menu_dropped_speech_and_footnotes_kept():
    doc = _doc()
    assert "Careers at the BIS" not in doc
    assert "About the BIS" not in doc
    assert "Silicon Valley Bank" in doc
    # footnote text (inside the accordion) is kept
    assert "The views expressed here are my own" in doc
    assert "<h1>Michelle W Bowman: Supervisory modernisation</h1>" in doc
    assert "2026-10-19" in doc


def test_document_is_marked_and_locked_down():
    doc = _doc()
    assert MARKER in doc
    assert "Content-Security-Policy" in doc and "default-src 'none'" in doc
    assert is_speech_text_document(doc.encode())
    assert not is_speech_text_document(PAGE)


def test_hostile_markup_is_removed():
    words = " ".join(["word"] * 120)
    body = (f"<p style='color:red' onclick='x()'>{words}</p>"
            "<script>alert(1)</script>"
            "<iframe src='file:///etc/passwd'>leak</iframe>"
            "<img src='file:///app/secret.png' alt='pic'>"
            "<a href='file:///x' onmouseover='y()'>link text</a>"
            "<link rel='stylesheet' href='http://10.0.0.1/a.css'>"
            "<object data='file:///x'>obj</object>"
            "<svg><text>svgtext</text></svg>"
            "<table><tr><td colspan='2' class='c'>cell</td></tr></table>")
    body_out = _doc(_page(body)).split("</head>", 1)[1]
    for bad in ("<script", "<iframe", "<img", "<link", "<object", "<svg", "<a ",
                "file:", "onclick", "onmouseover", "style=", "href", "class=",
                "alert(1)", "leak", "svgtext", "10.0.0.1"):
        assert bad not in body_out, bad
    assert "link text" in body_out          # unwrapped, text kept
    assert '<td colspan="2">cell</td>' in body_out


def test_no_match_is_missing():
    with pytest.raises(SpeechTextMissing):
        _doc(b"<html><body><nav>Careers at the BIS</nav><p>text</p></body></html>")


def test_too_short_is_missing_at_the_threshold():
    with pytest.raises(SpeechTextMissing):
        _doc(_page("<p>" + " ".join(["w"] * 99) + "</p>"), min_words=100)
    assert "w w" in _doc(_page("<p>" + " ".join(["w"] * 100) + "</p>"), min_words=100)


def test_several_matches_kept_in_page_order():
    page = (b"<html><body><article><div class='text__component'><p>first "
            + b"a " * 60 + b"</p></div><aside>menu</aside><div class='text__component'>"
            b"<p>second " + b"b " * 60 + b"</p></div></article></body></html>")
    doc = _doc(page)
    assert doc.index("first") < doc.index("second")
    assert "menu" not in doc


def test_title_is_escaped():
    doc = speech_text_document(PAGE, title="A <b>&</b>", date_text="", selector=SEL,
                               min_words=100).decode()
    assert "<h1>A &lt;b&gt;&amp;&lt;/b&gt;</h1>" in doc


@pytest.mark.parametrize("url,expected", [
    ("https://www.bis.org/speeches/20261019-supervisory-modernisation", True),
    ("https://bis.org/speeches/20261019-x", True),
    ("http://www.bis.org/speeches/20261019-x", True),
    ("https://www.bis.org/speeches/20261019-x.pdf", False),
    ("https://www.bis.org/speeches/20261019-x.PDF", False),
    ("https://www.bis.org/review/r260630d.htm", False),
    ("https://www.ecb.europa.eu/speeches/20261019-x", False),
    ("https://www.bis.org.evil.example/speeches/x", False),
    ("https://www.bis.org/speeches/", False),
])
def test_is_bis_speech_page(url, expected):
    assert is_bis_speech_page(url) is expected


def test_config_defaults_and_validation():
    cfg = Config()
    assert cfg.bis_speech_text_selector == SEL
    assert cfg.bis_speech_min_words == 100
    with pytest.raises(ValueError):
        Config(bis_speech_min_words=0)
    with pytest.raises(ValueError):
        Config(bis_speech_text_selector="")


def test_source_line_and_nested_matches_once():
    inner = "<div class='text__component'><p>" + "n " * 120 + "</p></div>"
    page = f"<html><body><article><div class='text__component'>{inner}</div></article></body></html>".encode()
    doc = speech_text_document(page, title="t", date_text="", selector=SEL, min_words=100,
                               source_url="https://www.bis.org/speeches/x?a=<b>").decode()
    assert len(doc.split("</head>")[1].split()) < 140       # 120 words once, not twice
    assert "<p>Source: https://www.bis.org/speeches/x?a=&lt;b&gt;</p>" in doc


def test_unwrapped_blocks_do_not_glue_words():
    page = _page("<div>alpha</div><div>beta</div><p>" + "w " * 120 + "</p>")
    assert "alphabeta" not in _doc(page)


def test_inline_tags_do_not_split_words():
    page = _page("<p>" + "w " * 110 + "central bank<span>s</span>, <a href='#f'>see</a>.</p>")
    doc = _doc(page)
    assert "central banks," in doc and "see." in doc


@pytest.mark.parametrize("tag", ["center", "hgroup", "my-widget", "label", "div"])
def test_unlisted_wrappers_still_separate_words(tag):
    page = _page(f"<{tag}>alpha</{tag}><{tag}>beta</{tag}><p>" + "w " * 120 + "</p>")
    assert "alphabeta" not in _doc(page)
