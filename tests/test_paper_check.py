"""TASK-175: is a candidate PDF the row's paper (number + title, D3)."""
from __future__ import annotations

from cb_corpus.abstract_rules import PaperNumber, load_rules
from cb_corpus.config import Config
from cb_corpus.paper_check import (CheckOpts, check_paper, normalise_tokens, pdf_text,
                                   title_in_text)
from tests.abstract_pdf_helpers import encrypt, make_pdf

RULES = load_rules()
OPTS = CheckOpts()
FEDS_95_37 = PaperNumber("fedgfe", "95-37", 1995, 37, "")
TITLE = "An Analysis of Time-Series Estimates of Capacity Utilization"
URL = "https://fraser.stlouisfed.org/files/docs/publications/bog_feds/feds_1995-037.pdf"


def _check(body, *, title=TITLE, number=FEDS_95_37, url=URL, opts=OPTS):
    return check_paper(body, title=title, number=number, url=url, rules=RULES,
                       cfg=Config(), opts=opts)


def _score(title, text):
    return title_in_text(title, text, RULES, min_tokens=OPTS.title_min_tokens,
                         min_overlap=OPTS.title_min_overlap)


def test_the_paper_passes():
    body = make_pdf([["Finance and Economics Discussion Series", "95-37",
                      "AN ANALYSIS OF TIME-SERIES ESTIMATES", "OF CAPACITY UTILIZATION"]])
    assert _check(body) is None


def test_ligatures_fold_at_string_level():
    assert normalise_tokens("Ef\ufb01cient \ufb01nancial \ufb02ows", RULES) == \
        ["efficient", "financial", "flows"]
    assert _score("Efficient financial flows and markets", "Ef\ufb01cient \ufb01nancial "
                  "\ufb02ows and markets").ok


def test_accented_title_matches():
    assert _score("Les déterminants de l'inflation au Québec",
                  "LES DETERMINANTS DE L'INFLATION AU QUEBEC").ok


def test_escaped_quote_title():
    assert _score('What is \\"core\\" inflation in practice', 'What is "core" inflation '
                  'in practice?').ok


def test_short_title_needs_phrase():
    ok = _score("Output gaps", "Working paper. Output gaps and inflation.")
    assert ok.ok and ok.mode == "phrase"
    bad = _score("Output gaps", "Gaps in output are discussed")
    assert not bad.ok and bad.mode == "phrase"


def test_long_title_overlap_threshold():
    title = "monetary policy rules inflation targeting regimes"  # 6 tokens
    five = _score(title, "monetary policy rules inflation targeting")
    assert five.ok and five.mode == "overlap"
    three = _score(title, "monetary policy rules")
    assert not three.ok
    body = make_pdf([["95-37", "monetary policy rules"]])
    assert _check(body, title=title).startswith("title-mismatch:")


def test_scattered_words_are_not_the_title():
    title = "Monetary Policy and Inflation Expectations"
    filler = " ".join(f"word{i}" for i in range(40))
    text = f"monetary shocks {filler} wage expectations {filler} inflation responds {filler} policy"
    assert not _score(title, text).ok
    assert _score(title, f"{filler} Monetary policy and inflation expectations {filler}").ok


def test_one_letter_tokens_do_not_count():
    assert normalise_tokens("Canada's U.S. money demand", RULES) == ["canada", "money", "demand"]
    s = _score("Canada's Money Demand: A Survey of the Evidence", "Canada money survey")
    assert not s.ok


def test_short_title_must_be_on_first_page():
    body = make_pdf([["95-37", "Something else entirely"], ["we estimate output gaps"]])
    assert _check(body, title="Output gaps").startswith("title-mismatch")
    body = make_pdf([["95-37", "Output gaps"], ["text"]])
    assert _check(body, title="Output gaps") is None


def test_stopword_only_title_unusable():
    assert _score("Of the and", "of the and").mode == "unusable"
    assert _check(make_pdf([["95-37", "of the and"]]), title="Of the and") == "title-unusable"
    assert _check(make_pdf([["95-37", "x"]]), title="") == "title-unusable"


def test_encrypted_or_broken_pdf_is_no_text():
    paper = make_pdf([["95-37", TITLE]])
    assert _check(encrypt(paper, user_password="secret")) == "no-text"
    broken = b"%PDF-1.4\n" + b"0" * 2000 + b"\n%%EOF\n"
    assert _check(broken) == "no-text"


def test_owner_password_only_pdf_is_read():
    paper = make_pdf([["95-37", TITLE]])
    assert _check(encrypt(paper, user_password="")) is None


def test_pdf_text_limits_pages():
    body = make_pdf([["one"], ["two"], ["three"]])
    text = pdf_text(body, 2)
    assert "two" in text and "three" not in text


def test_different_paper_number_right_title_wrong():
    body = make_pdf([["95-37", "Bank capital and the credit crunch of the early nineties"]])
    assert _check(body).startswith("title-mismatch:")


def test_title_right_number_wrong():
    body = make_pdf([["95-38", TITLE]])
    url = URL.replace("1995-037", "1995-038")
    assert _check(body, url=url) == "number-mismatch"


def test_non_paper_name():
    body = make_pdf([["95-37", TITLE]])
    assert _check(body, url=URL.replace(".pdf", "_appendix.pdf")) == "non-paper-name"


def test_first_page_number_mode():
    boe = PaperNumber("boeewp", "705", None, 705, "")
    title = "Unconventional monetary policy and the portfolio choice of international mutual funds"
    url = "https://www.bankofengland.co.uk/-/media/boe/files/working-paper/2018/unconventional.pdf"
    good = make_pdf([["Staff Working Paper No. 705", title]])
    assert _check(good, title=title, number=boe, url=url) is None
    big = PaperNumber("boeewp", "1020", None, 1020, "")
    comma = make_pdf([["Staff Working Paper No. 1,020", title]])
    assert _check(comma, title=title, number=big, url=url) is None
    other = make_pdf([["Staff Working Paper No. 706", title]])
    assert _check(other, title=title, number=boe, url=url) == "number-mismatch"


def test_no_number_is_refused():
    assert _check(make_pdf([[TITLE]]), number=None) == "no-number"


def test_html_bytes_for_pdf_url():
    html = b"<html><body>Please accept cookies</body></html>" + b" " * 2000
    assert _check(html).startswith("not a PDF")


def test_small_pdf_refused_by_content_check():
    tiny = make_pdf([["95-37", TITLE]], pad=1)
    cfg = Config(min_pdf_bytes=100_000)
    assert check_paper(tiny, title=TITLE, number=FEDS_95_37, url=URL, rules=RULES,
                       cfg=cfg, opts=OPTS).startswith("too small")
