"""TASK-175: resolvers per host family, on the saved pages (no network)."""
from __future__ import annotations

from cb_corpus.abstract_resolvers import resolve
from cb_corpus.abstract_rules import load_rules, paper_number
from cb_corpus.abstract_types import ResolveCtx
from tests.abstract_fixture_session import polite_over_fixtures

RULES = load_rules()


def _row(document_url, series=None, number=None, year=2000, alt_urls=None, title="T"):
    src = (f"https://ideas.repec.org/p/x/{series}/{number}.html" if series
           else "https://www.ecb.europa.eu/foedb/dbs/foedb/publications.en")
    return {"document_url": document_url, "source_url": src, "year": year,
            "alt_urls": alt_urls or [], "title": title, "doc_id": "d1"}


def _resolve(row, *, ca_old_forms="skip", ca_index=None, stop_after=5):
    polite, session = polite_over_fixtures(stop_after=stop_after)
    ctx = ResolveCtx(rules=RULES, fetcher=polite, ca_old_forms=ca_old_forms,
                     ca_index=ca_index or {})
    return resolve(row, paper_number(row, RULES), ctx), session


# -- Federal Reserve ---------------------------------------------------------------

def test_fed_abs_picks_pap_and_url_forms_include_moved_paths():
    row = _row("http://www.federalreserve.gov/pubs/feds/2005/200533/200533abs.html",
               "fedgfe", "2005-33", 2005)
    res, _ = _resolve(row)
    assert res.kind == "pdf"
    assert res.candidates == ["https://www.federalreserve.gov/pubs/feds/2005/200533/200533pap.pdf"]
    assert "https://www.federalreserve.gov/econres/feds/files/2005033pap.pdf" in res.url_forms
    assert res.candidates[0] in res.url_forms


def test_fed_alt_url_first():
    alt = "https://www.federalreserve.gov/econres/feds/files/200533pap.pdf"
    row = _row("http://www.federalreserve.gov/pubs/feds/2005/200533/200533abs.html",
               "fedgfe", "2005-33", 2005, alt_urls=[alt])
    res, _ = _resolve(row)
    assert res.candidates[0] == alt


def test_fed_ifdp_drops_technical_appendix():
    row = _row("http://www.federalreserve.gov/pubs/ifdp/2010/1004/default.htm",
               "fedgif", "1004", 2010)
    res, _ = _resolve(row)
    assert res.kind == "pdf"
    assert res.candidates == ["https://www.federalreserve.gov/pubs/ifdp/2010/1004/ifdp1004.pdf"]


def test_fed_year_index_number_picks_one():
    row = _row("http://www.federalreserve.gov/econresdata/feds/2015/index.htm",
               "fedgfe", "2015-75", 2015)
    res, _ = _resolve(row)
    assert res.candidates == [
        "https://www.federalreserve.gov/econresdata/feds/2015/files/2015075pap.pdf"]


def test_fed_document_url_is_pdf_stored_as_html():
    url = "https://www.federalreserve.gov/pubs/feds/2005/200533/200533pap.pdf"
    res, _ = _resolve(_row(url, "fedgfe", "2005-33", 2005))
    assert res.kind == "pdf" and res.candidates[0] == url


# -- FRASER --------------------------------------------------------------------------

def test_fraser_pdf_from_page_source():
    row = _row("https://fraser.stlouisfed.org/title/finance-economics-discussion-series-1491/"
               "analysis-time-series-estimates-capacity-utilization-717934", "fedgfe", "95-37", 1995)
    res, _ = _resolve(row)
    assert res.candidates == [
        "https://fraser.stlouisfed.org/docs/publications/bog_feds/feds_1995-037.pdf"]


def test_fraser_yearless_number():
    row = _row("https://fraser.stlouisfed.org/title/finance-economics-discussion-series-1491/"
               "rational-addiction-learning-regret-717818", "fedgfe", "216", 1992)
    res, _ = _resolve(row)
    assert res.candidates == [
        "https://fraser.stlouisfed.org/docs/publications/bog_feds/feds_1992-216.pdf"]


# -- Bank of Canada (OAR) ------------------------------------------------------------

def test_oar_doi_location_without_follow_and_record_page_never_requested():
    row = _row("https://doi.org/10.34989/swp-2003-34", "bocawp", "03-34", 2003)
    res, session = _resolve(row)
    assert res.kind == "pdf"
    assert res.candidates == ["https://www.oar-rao.bank-banque-canada.ca/record/1295/files/wp03-34.pdf"]
    assert res.found_date == "2003" and res.found_date_source == "oar-269a"
    assert "https://www.oar-rao.bank-banque-canada.ca/record/1295" not in session.calls


def test_ca_old_forms_from_index():
    old = "http://www.bankofcanada.ca/wp-content/uploads/2010/02/wp03-34.pdf"
    index = [(old, "20131002152924", "D"),
             ("http://www.bankofcanada.ca/wp-content/uploads/2010/02/wp03-35.pdf", "2013", "E")]
    row = _row("https://doi.org/10.34989/swp-2003-34", "bocawp", "03-34", 2003)
    res, session = _resolve(row, ca_old_forms="required", ca_index={2010: index})
    assert not any("uploads%2F2003" in u for u in session.calls)      # before the first year
    assert old in res.url_forms
    assert not any("wp03-35" in u for u in res.url_forms)


def test_ca_prefix_index_failure_is_unavailable():
    row = _row("https://doi.org/10.34989/swp-2003-34", "bocawp", "03-34", 2003)
    res, _ = _resolve(row, ca_old_forms="required")
    assert res.kind == "unresolved" and res.reason == "wayback-unavailable"


# -- SNB, RBA, BdF, BoE, BoJ, ECB, BdE ------------------------------------------------

def test_snb_pdf_link():
    row = _row("https://www.snb.ch/en/publications/research/working-papers/2013/working_paper_2013_06",
               "snbwpa", "2013-06", 2013)
    res, _ = _resolve(row)
    assert len(res.candidates) == 1 and res.candidates[0].endswith("working_paper_2013_06.n.pdf")


def test_rba_new_pdf_link():
    res, _ = _resolve(_row("https://www.rba.gov.au/publications/rdp/1985/8502.html",
                           "rbardp", "rdp8502", 1985))
    assert res.candidates == ["https://www.rba.gov.au/publications/rdp/1985/pdf/rdp8502.pdf"]


def test_rba_old_paper_page_pdf_and_sections_fallback_in_toc_order():
    res, _ = _resolve(_row("https://www.rba.gov.au/publications/rdp/1979/7903.html",
                           "rbardp", "rdp7903", 1979))
    assert res.kind == "pdf"
    assert res.candidates == ["https://www.rba.gov.au/publications/rdp/1979/pdf/rdp7903.pdf"]
    base = "https://www.rba.gov.au/publications/rdp/1979/7903/"
    assert res.render_fallback[:3] == [base, base + "introduction.html",
                                       base + "some-general-considerations.html"]
    assert res.render_fallback[-1] == base + "references.html"


def test_bdf_live_page():
    row = _row("https://publications.banque-france.fr/prevision-de-la-circulation-des-billets-en-"
               "euros-laide-de-modeles-structurels-de-series-temporelles", "banfra", "919", 2023)
    res, _ = _resolve(row)
    assert res.candidates == [
        "https://publications.banque-france.fr/sites/default/files/medias/documents/wp919.pdf"]


def test_bdf_dead_link_gives_wayback_url_forms():
    url = "https://www.banque-france.fr/sites/default/files/medias/documents/dt625.pdf"
    res, _ = _resolve(_row(url, "banfra", "625", 2017))
    assert res.kind == "pdf" and res.candidates == [] and res.url_forms == [url]
    assert res.dead


def test_page_with_pdfs_none_matching_is_unresolved():
    row = _row("http://www.federalreserve.gov/pubs/ifdp/2010/1004/default.htm",
               "fedgif", "1005", 2010)
    res, _ = _resolve(row)
    assert res.kind == "unresolved" and res.reason == "no-matching-pdf"


def test_boe_first_page_series_keeps_slug_pdf():
    row = _row("https://www.bankofengland.co.uk/working-paper/2017/volatility-in-equity-markets-"
               "and-monetary-policy-rate-uncertainty", "boeewp", "705", 2017)
    res, _ = _resolve(row)
    assert len(res.candidates) == 1 and res.candidates[0].endswith("rate-uncertainty.pdf")


def test_page_without_any_pdf_is_render_page():
    boj = "https://www.boj.or.jp/en/research/wps_rev/wps_1998/cwp98e05.htm"
    res, _ = _resolve(_row(boj, "bojwps", "98-e-5r", 1998))
    assert res.kind == "render-page" and res.render_urls == [boj]
    ecb = "https://www.ecb.europa.eu/press/accounts/2026/html/ecb.mg261126~ccf28c8071.en.html"
    res, _ = _resolve(_row(ecb))
    assert res.kind == "render-page" and res.render_urls == [ecb]


def test_bde_host_rewrite():
    url = ("https://previsualizacion.bde.es/f/webbe/SES/Secciones/Publicaciones/"
           "PublicacionesSeriadas/DocumentosTrabajo/26/Files/dt2641e.pdf")
    res, session = _resolve(_row(url, "wpaper", "2641e", 2026))
    rewritten = url.replace("previsualizacion.bde.es", "www.bde.es")
    assert session.calls[-1] == rewritten
    assert rewritten in res.url_forms and url in res.url_forms


def test_no_number_with_pdf_is_unresolved():
    row = _row("https://www.snb.ch/en/publications/research/working-papers/2013/working_paper_2013_06")
    res, _ = _resolve(row)
    assert res.kind == "unresolved" and res.reason == "no-number"


def test_challenge_is_unresolved_reason_challenge():
    row = _row("https://www.oar-rao.bank-banque-canada.ca/record/1352", "bocawp", "06-2", 2006)
    res, _ = _resolve(row)
    assert res.kind == "unresolved" and res.reason == "challenge"



def test_paper_page_transient_failure_is_unresolved_not_render():
    from cb_corpus.abstract_resolvers import resolve as _r
    polite, session = polite_over_fixtures()
    session.add("https://www.rba.gov.au/publications/rdp/1979/7903/", 503, b"")
    row = _row("https://www.rba.gov.au/publications/rdp/1979/7903.html", "rbardp", "rdp7903", 1979)
    ctx = ResolveCtx(rules=RULES, fetcher=polite, ca_old_forms="skip")
    res = _r(row, paper_number(row, RULES), ctx)
    assert res.kind == "unresolved" and res.reason == "fetch-failed:503"
