"""The compact list of the public package (cb_corpus/library/listfile.py)."""
import gzip
import json
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from cb_corpus.library import listfile as lf
from tests import test_replace_artifact_swap as swap

WHEN = datetime(2026, 12, 27, tzinfo=timezone.utc)
MANIFESTS = Path(__file__).resolve().parents[1] / "data" / "manifest"


def row(**kw):
    base = {"corpus": "central-bank", "source_code": "ecb", "doc_type": "A3", "title": "Minutes",
            "document_url": "https://www.ecb.europa.eu/a.pdf", "source_url": "", "date": "2024-03-07",
            "date_precision": "day", "mime_type": "application/pdf", "sha256": "ab" * 32,
            "html_path": None, "provenance": "bank_site", "doc_id": "0" * 16, "alt_urls": []}
    return {**base, **kw}


def doc(**kw):
    return lf.document_from_row(row(**kw))


def write(tmp_path, rows, name="l.gz", when=WHEN, revision="c" * 40):
    out = tmp_path / name
    data = "".join(json.dumps(r) + "\n" for r in rows).encode()
    lf.write_list({"ecb.jsonl": data}, revision, when, out)
    return out


# -- links and format ------------------------------------------------------

OLD = "https://www.bis.org/review/r130205i.pdf"
NEW = "https://www.bis.org/speeches/20130205-new-models.pdf"


def test_old_bis_link_goes_last():
    d = doc(document_url=OLD, alt_urls=[NEW], date="2013-02-05")
    assert (d.url, d.fallback_urls, d.format) == (NEW, (OLD,), "pdf")
    assert not d.stored_as_page


def test_old_bis_link_with_two_pdfs_takes_the_nearest_date():
    far = "https://www.bis.org/speeches/20130301-new-models.pdf"
    d = doc(document_url=OLD, alt_urls=[far, NEW], date="2013-02-04")
    assert (d.url, d.fallback_urls) == (NEW, (far, OLD))


def test_old_bis_link_alone_is_listed_as_it_is():
    d = doc(document_url=OLD, alt_urls=[])
    assert (d.url, d.fallback_urls, d.format) == (OLD, (), "pdf")


def test_page_with_a_bank_pdf_alternate_gives_the_pdf_first():
    page = "https://www.federalreserve.gov/econres/feds/x.htm"
    pdf = "https://www.federalreserve.gov/econres/feds/files/2021040pap.pdf"
    d = doc(source_code="us", document_url=page, alt_urls=[pdf], mime_type="text/html")
    assert (d.url, d.fallback_urls, d.format, d.stored_as_page) == (pdf, (page,), "pdf", True)


def test_page_the_harvester_printed_is_html():
    d = doc(document_url="https://www.ecb.europa.eu/a.en.html", html_path="raw/ecb/A3/x.html")
    assert (d.format, d.stored_as_page) == ("html", True)


def test_other_type_keeps_its_extension():
    d = doc(document_url="https://www.riksbank.se/x.xlsx",
            mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert (d.format, d.stored_as_page) == ("xlsx", False)


@pytest.mark.parametrize("alt", [
    "https://libkey.io/x", "https://web.archive.org/web/1/x.pdf", "https://www.econstor.eu/x.pdf",
    "https://notbis.org/x.pdf", "https://evilbde.es/x.pdf", "https://www.bis.org.evil.com/x.pdf",
    "ftp://www.bis.org/x.pdf", "https://[bad/x.pdf"])
def test_fallbacks_off_the_banks_are_dropped(alt):
    assert doc(alt_urls=[alt]).fallback_urls == ()


@pytest.mark.parametrize("alt", [
    "https://bis.org/x.pdf", "http://www.riksbank.com/x.pdf", "https://www.ecb.europa.eu:443/x.pdf",
    "https://www.oar-rao.bank-banque-canada.ca/record/1", "https://WWW.BDE.ES/x.pdf"])
def test_fallbacks_of_banks_are_kept(alt):
    assert doc(alt_urls=[alt]).fallback_urls == (alt,)


def test_main_link_is_kept_wherever_it_is_and_never_repeated():
    u = "https://www.econstor.eu/bitstream/1/x.pdf"
    ok = "https://www.bundesbank.de/x.pdf"
    d = doc(source_code="de", document_url=u, alt_urls=[u, ok, ok])
    assert (d.url, d.fallback_urls) == (u, (ok,))


# A row whose abstract page got its paper (`replace-artifact`, action `paper`).
ABSTRACT = "https://fraser.stlouisfed.org/title/feds-1491/risk-models-717921"
PAPER = "https://fraser.stlouisfed.org/files/docs/feds/1996/199626pap.pdf"


def swapped(**kw):
    return doc(**{"source_code": "us", "doc_type": "D1", "document_url": ABSTRACT,
                  "alt_urls": [PAPER], "artifact_origin": "paper", "artifact_url": PAPER,
                  "abstract_path": "raw/us/D1/1996/x.html", **kw})


def test_an_abstract_page_with_its_paper_gives_the_paper_only():
    d = swapped()       # though FRASER is no bank's own domain
    assert (d.url, d.fallback_urls, d.format, d.stored_as_page) == (PAPER, (), "pdf", False)


def test_the_paper_goes_before_the_other_links_of_a_bank():
    other = "https://www.federalreserve.gov/econres/feds/files/199626pap.pdf"
    d = swapped(alt_urls=[PAPER, other, "https://libkey.io/x"])
    assert (d.url, d.fallback_urls) == (PAPER, (other,))


def test_a_paper_replaced_since_gives_the_later_link_first():
    # `replace` puts the link it took in front of alt_urls and leaves artifact_url.
    later = "https://www.federalreserve.gov/econres/feds/files/199626pap.pdf"
    d = swapped(alt_urls=[later, PAPER])
    assert (d.url, d.fallback_urls) == (later, (PAPER,))


@pytest.mark.parametrize("main", [PAPER, "https://www.federalreserve.gov/a.pdf"])
def test_a_main_link_that_is_a_pdf_is_kept_after_the_paper(main):
    d = swapped(document_url=main)
    assert (d.url, *d.fallback_urls) == tuple(dict.fromkeys([PAPER, main]))


@pytest.mark.parametrize("kw", [
    {"artifact_url": None}, {"artifact_url": "ftp://x/y.pdf"}, {"artifact_url": "https://[bad"},
    {"artifact_url": 3}, {"artifact_url": "https://web.archive.org/web/2005id_/" + PAPER},
    {"artifact_origin": "rendered-page"}])
def test_without_a_usable_paper_link_the_main_link_stays(kw):
    assert swapped(alt_urls=[], **kw).url == ABSTRACT


def test_the_row_the_harvester_really_writes(tmp_path):
    cfg = swap._setup(tmp_path, [swap._row("d" * 16)])
    evidence = swap._evidence(tmp_path, cfg, "d" * 16)
    plan = swap._plan(tmp_path, [["d" * 16, *swap.PAPER_LINE[1:]]])
    swap._run(cfg, plan, write=True, fetch=swap.Fetch({swap.RAW: swap.PDF}), evidence=evidence)
    [r] = swap._rows(cfg).values()
    d = lf.document_from_row(r)
    assert (d.url, d.fallback_urls, d.format, d.stored_as_page) == (swap.PAP, (), "pdf", False)
    assert d.sha256 == swap.sha(swap.PDF)


# -- writing and reading ---------------------------------------------------

def test_round_trip_and_same_bytes(tmp_path):
    rows = [row(doc_id="1" * 16, title="Décision de politique monétaire"),
            row(doc_id="2" * 16, date=None, date_precision=None)]
    a, b = write(tmp_path, rows, "a.gz"), write(tmp_path, rows, "b.gz")
    assert a.read_bytes() == b.read_bytes()
    got = lf.read_list(a, "shipped")
    assert got.documents == tuple(lf.document_from_row(r) for r in rows)
    assert (got.revision, got.revision_date, got.origin) == ("c" * 40, WHEN, "shipped")
    assert got.documents[1].date is None and got.documents[1].date_precision == ""


@pytest.mark.parametrize("data, says", [
    (b'{"corpus": "central-ba', "line 1"),
    (b"[]\n", "line 1"),
    (json.dumps(row(corpus="company")).encode(), "line 1"),
    (json.dumps(row(date="2024-13-01")).encode(), "line 1"),
    (json.dumps(row(document_url="")).encode(), "line 1"),
    ((json.dumps(row()) + "\n" + json.dumps(row())).encode(), "line 2")])
def test_a_bad_row_stops_the_build_and_leaves_no_file(tmp_path, data, says):
    out = tmp_path / "l.gz"
    with pytest.raises(lf.ListError, match=f"ecb.jsonl.*{says}"):
        lf.write_list({"ecb.jsonl": data}, "c" * 40, WHEN, out)
    assert list(tmp_path.iterdir()) == []


def test_an_empty_list_is_refused(tmp_path):
    with pytest.raises(lf.ListError):
        lf.write_list({}, "c" * 40, WHEN, tmp_path / "l.gz")


# -- which list is used ----------------------------------------------------

@pytest.fixture
def places(tmp_path, monkeypatch):
    monkeypatch.setattr(lf, "SHIPPED", tmp_path / "shipped.gz")
    home = tmp_path / "home"
    home.mkdir()
    return tmp_path, home


def test_newer_list_wins(places):
    tmp, home = places
    write(tmp, [row()], "shipped.gz")
    assert lf.load_list(home).origin == "shipped"
    write(home, [row()], lf.FILE_NAME, when=WHEN.replace(day=28))
    assert lf.load_list(home).origin == "refreshed"
    write(home, [row()], lf.FILE_NAME, when=WHEN.replace(day=2))
    assert lf.load_list(home).origin == "shipped"


def test_damaged_refreshed_list_is_ignored_with_a_warning(places, capsys):
    tmp, home = places
    good = write(tmp, [row()], "shipped.gz").read_bytes()
    schema = gzip.compress(b'{"schema": 99, "revision": "x", "revision_date": "2030-01-01T00:00:00+00:00", "count": 0}\n')
    for bad in (b"", b"no", good[:-20], gzip.compress(b"{}\n"), gzip.compress(b"\xff\n"), schema):
        (home / lf.FILE_NAME).write_bytes(bad)
        assert lf.load_list(home).origin == "shipped"
        assert "ignored" in capsys.readouterr().err


def test_a_list_missing_rows_is_damaged(tmp_path):
    p = write(tmp_path, [row(doc_id="1" * 16), row(doc_id="2" * 16)])
    lines = gzip.decompress(p.read_bytes()).splitlines(keepends=True)
    p.write_bytes(gzip.compress(b"".join(lines[:-1])))
    with pytest.raises(lf.ListError, match="1 documents.*2"):
        lf.read_list(p, "refreshed")


def test_no_list_names_update(places):
    with pytest.raises(lf.ListError, match="central-bank-corpus update"):
        lf.load_list(places[1])


# -- selection -------------------------------------------------------------

@pytest.mark.parametrize("kw, since, until, found", [
    (dict(date="2015-01-01", date_precision=None), "2015-06", None, True),
    (dict(date="2015-01-01", date_precision=None), "2016", None, False),
    (dict(date="2015-03-01", date_precision=None), "2015-03-15", None, True),
    (dict(date="2015-03-01", date_precision=None), "2015-04", None, False),
    (dict(date="2015-03-02", date_precision=None), "2015-03-15", None, False),
    (dict(date="2015-01-01", date_precision=None, provenance="bis_index"), "2015-02", None, False),
    (dict(date="2015-01-01", date_precision="day"), "2015-02", None, False),
    (dict(date="2015-03-01", date_precision="month"), "2015-03-31", None, True),
    (dict(date="2015-03-01", date_precision="month"), None, "2015-02", False),
    (dict(date="2015-01-01", date_precision="year"), "2015-12-31", "2016", True),
    (dict(date="2015-01-01", date_precision="year"), None, "2014", False),
    (dict(date="2024-02-29"), "2024-02", "2024-02", True),
    (dict(date="2024-03-01"), "2024-02", "2024-02", False),
    (dict(date="2024-12-31"), "2024", "2024", True)])
def test_period(kw, since, until, found):
    got, undated = lf.select([doc(**kw)], since=since, until=until)
    assert (len(got), undated) == (int(found), 0)


def test_precision_not_stated_is_said():
    assert doc(date_precision=None).date_precision == "unstated"


def test_undated_rows_are_counted_only_with_a_period():
    d = doc(date=None, date_precision=None)
    assert lf.select([d]) == ([d], 0)
    assert lf.select([d], since="2020") == ([], 1)
    assert lf.select([d], banks=["us"], since="2020") == ([], 0)


def test_bank_and_type():
    docs = [doc(), doc(source_code="us"), doc(doc_type="C1")]
    assert lf.select(docs, banks=["ECB"], types=["a3"])[0] == docs[:1]
    for bad in (dict(banks=["zz"]), dict(types=["Z9"])):
        with pytest.raises(ValueError, match="unknown"):
            lf.select(docs, **bad)


@pytest.mark.parametrize("bad", ["2015-13", "2015-02-30", "15", "", "2015-1", "2015-01-01T00", "٢٠١٥"])
def test_bad_dates_are_refused(bad):
    with pytest.raises(ValueError, match="YYYY"):
        lf.select([], since=bad)


def test_since_after_until_is_refused():
    with pytest.raises(ValueError, match="after"):
        lf.select([], since="2016", until="2015")


def test_the_hash_of_a_rendering_changes_nothing_for_a_reader():
    """`local_sha256` is about the harvester's own copy, which nobody downloads."""
    page = dict(html_path="raw/a.html", document_url="https://www.ecb.europa.eu/a.html")
    assert doc(**page, local_sha256="cd" * 32) == doc(**page)


# -- the real data ---------------------------------------------------------

@pytest.mark.skipif(not MANIFESTS.is_dir(), reason="no data/ here")
def test_real_manifests(tmp_path):
    files = {p.name: p.read_bytes() for p in MANIFESTS.glob("*.jsonl")}
    n = lf.write_list(files, "c" * 40, WHEN, tmp_path / "l.gz")
    docs = lf.read_list(tmp_path / "l.gz", "shipped").documents
    assert len(docs) == n > 40_000
    kind = Counter()
    for d in docs:
        old = [u for u in (d.url, *d.fallback_urls) if "bis.org/review/" in u]
        if old:
            kind["swapped" if d.url != old[0] else "alone"] += 1
        if d.stored_as_page:
            kind[d.format] += 1
    assert kind["swapped"] > 17_000 and kind["alone"] < 100
    assert kind["pdf"] > 1_900 and kind["html"] > 3_300
