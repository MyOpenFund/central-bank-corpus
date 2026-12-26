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


def test_stale_latin1_meta_on_a_utf8_page_with_a_stray_byte_stays_utf8():
    body = ('<meta charset="iso-8859-1"><p>' + "Zürich – " * 10 + "</p>").encode() + b"\xff"
    text = decode_text(body)
    assert text.count("Zürich") == 10 and "Ã" not in text


def test_iso_8859_1_is_read_as_cp1252_like_browsers():
    body = b'<meta charset="iso-8859-1"><p>\x93Z\xfcrich\x94</p>'
    assert "\u201cZürich\u201d" in decode_text(body)


def test_shift_jis_with_cp932_characters():
    body = '<meta charset="Shift_JIS"><p>日本銀行 ① ㈱</p>'.encode("cp932")
    assert "日本銀行 ① ㈱" in decode_text(body)


@pytest.mark.parametrize("label,codec,text", [("x-sjis", "cp932", "日本銀行"),
                                              ("gb2312", "gb18030", "中国人民银行 镕"),
                                              ("euc-kr", "cp949", "한국은행")])
def test_browser_aliases(label, codec, text):
    body = f'<meta charset="{label}"><p>{text}</p>'.encode(codec)
    assert text in decode_text(body)


def test_charset_inside_a_description_is_not_a_declaration():
    body = (b'<meta name="description" content="about charset=koi8-r">'
            b'<p>Banque de France \xe9t\xe9</p>')
    assert "Banque de France été" in decode_text(body)


def test_utf16_xml_declaration_without_bom_is_ignored():
    body = b'<?xml version="1.0" encoding="UTF-16"?><loc>Z\xfcrich</loc>'
    assert "Zürich" in decode_text(body)


def test_http_equiv_with_content_first():
    body = (b'<meta content="text/html; charset=windows-1252" http-equiv="Content-Type">'
            b'<p>\x93Z\xfcrich\x94</p>')
    assert "\u201cZürich\u201d" in decode_text(body)


# TASK-185 (review 12-23, m1): an English page with one good accented letter
# and one stray cp1252 byte used to fall to cp1252, turning "é" into "Ã©".
_M1_BODY = ("<title>Rapport sur la politique monétaire</title><p>the Bank".encode()
            + b"\x92s view</p>")


def test_a_page_declaring_utf8_with_a_stray_byte_keeps_its_accents():
    text = decode_text(b'<meta charset="utf-8">' + _M1_BODY)
    assert "monétaire" in text and "\ufffd" in text


def test_an_undeclared_mostly_utf8_page_with_a_stray_byte_keeps_its_accents():
    text = decode_text(_M1_BODY)
    assert "monétaire" in text and "\ufffd" in text


def test_an_undeclared_latin1_page_with_one_accidental_utf8_pair_stays_latin1():
    # "\xc9\xa9" is a valid UTF-8 pair by accident; four Latin-1 letters say otherwise
    body = b"<p>\xe9t\xe9 \xe0 Z\xfcrich \xc9\xa9</p>"
    assert "été à Zürich" in decode_text(body)


# TASK-185 (review 12-23, m2): a declared name that is not a text encoding
# made the decode raise (hex, base64, zlib...) or rewrite the text (utf-7,
# unicode_escape). Whatever a page declares, decode_text never raises.
@pytest.mark.parametrize("label", [
    "hex", "base64", "zlib", "bz2", "uu", "quopri", "rot13", "undefined", "idna",
    "punycode", "utf-7", "unicode_escape", "raw_unicode_escape", "utf-8-sig",
])
def test_a_declared_codec_that_is_not_a_text_encoding_falls_back_to_cp1252(label):
    body = f'<meta charset="{label}"><p>'.encode() + b"Z\xfcrich +ADw-script+AD4- \\u0041</p>"
    text = decode_text(body)
    assert "Zürich +ADw-script+AD4- \\u0041" in text


def test_decode_text_never_raises_on_random_bytes():
    import random
    rng = random.Random(185)
    heads = [b'<meta charset="%s">' % n.encode() for n in
             ("utf-8", "iso-8859-2", "shift_jis", "hex", "utf-16", "gb2312", "euc-kr", "")]
    for _ in range(2000):
        body = rng.choice(heads) + bytes(rng.randrange(256) for _ in range(rng.randrange(64)))
        assert isinstance(decode_text(body), str)


def test_a_nul_in_the_declared_charset_does_not_raise():
    assert isinstance(decode_text(b'<meta charset="a\x00b">\xe9\xc3\xa9\xff\xff\xff'), str)


def test_a_latin1_page_mislabelled_utf8_with_one_accidental_pair_stays_latin1():
    # "\xc9\xbb" (cp1252 "É»") is a valid UTF-8 pair by accident; three stray bytes
    body = b'<meta charset="utf-8"><p>PR\xc9\xbb \xe0 c\xf4t\xe9</p>'
    assert "à côté" in decode_text(body)
