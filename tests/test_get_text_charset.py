"""TASK-86 (deep review 12-03): `Fetcher.get_text` decoded every page as UTF-8
with replacement, so a Latin-1 page gave "Z\ufffdrich"."""
from __future__ import annotations

import pytest

from cb_corpus.config import Config
from cb_corpus.http import Fetcher, decode_text


def _f(body: bytes, mime: str = "text/html") -> Fetcher:
    f = Fetcher(Config())
    f.get_bytes = lambda url: (body, mime)
    return f


def test_latin1_page_declared_in_meta():
    body = b'<html><head><meta charset="iso-8859-1"></head><body>Z\xfcrich</body></html>'
    assert "Zürich" in _f(body).get_text("https://www.snb.ch/x")


def test_latin1_page_declared_in_http_equiv():
    body = (b'<html><head><meta http-equiv="Content-Type" content="text/html; charset=windows-1252">'
            b'</head><body>\x93Z\xfcrich\x94</body></html>')
    assert "\u201cZürich\u201d" in decode_text(body)


def test_latin1_page_without_any_declaration():
    assert decode_text(b"<p>Banque de France \xe9t\xe9 Z\xfcrich</p>") == "<p>Banque de France été Zürich</p>"


def test_utf8_page_stays_utf8():
    assert decode_text("<p>Zürich – €</p>".encode()) == "<p>Zürich – €</p>"


def test_utf8_page_with_one_stray_byte_stays_utf8():
    body = ("<p>" + "Zürich – € " * 20 + "</p>").encode() + b"\xff"
    text = decode_text(body)
    assert text.count("Zürich") == 20 and text.endswith("\ufffd")


def test_xml_declaration_encoding():
    body = b'<?xml version="1.0" encoding="ISO-8859-1"?><urlset><loc>Z\xfcrich</loc></urlset>'
    assert "Zürich" in decode_text(body)


def test_a_meta_charset_that_lies_about_utf8_falls_back():
    # declared utf-8, bytes are Latin-1 throughout
    body = b'<meta charset="utf-8"><p>\xe9t\xe9 \xe0 Z\xfcrich</p>'
    assert "été à Zürich" in decode_text(body)


def test_an_unknown_declared_charset_is_ignored():
    body = '<meta charset="klingon-8"><p>Zürich</p>'.encode()
    assert "Zürich" in decode_text(body)


def test_utf8_bom():
    assert decode_text(b"\xef\xbb\xbf<p>Z\xc3\xbcrich</p>") == "<p>Zürich</p>"


@pytest.mark.parametrize("bom,codec", [(b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")])
def test_utf16_bom(bom, codec):
    assert decode_text(bom + "<p>Zürich</p>".encode(codec)) == "<p>Zürich</p>"


def test_valid_utf8_wins_over_a_stale_latin1_meta():
    body = '<meta charset="iso-8859-1"><p>Zürich</p>'.encode()
    assert "Zürich" in decode_text(body)


def test_a_declared_multibyte_charset():
    body = '<meta charset="shift_jis"><p>日本銀行</p>'.encode("shift_jis")
    assert "日本銀行" in decode_text(body)
