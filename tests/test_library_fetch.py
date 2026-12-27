"""Downloads of the public package (cb_corpus/library/fetch.py)."""
import dataclasses
import errno
import hashlib
import json
from datetime import date
from pathlib import Path

import pytest

import cb_corpus
import cb_corpus.library as library
from cb_corpus.library import fetch
from cb_corpus.library.listfile import Document
from cb_corpus.library.polite import Politeness, PoliteClient
from tests.fake_web import Reply, Web, moved

PDF = b"%PDF-1.7\n" + b"x" * 2000 + b"\n%%EOF\n"
HTML = b"<!DOCTYPE html><html><body>words</body></html>"
U = "https://www.ecb.europa.eu/a.pdf"
PAGE = "https://www.ecb.europa.eu/a.en.html"


def doc(n=1, **kw):
    base = dict(bank="ecb", type="A3", title="Minutes of March", url=U, fallback_urls=(),
                source_url="", date=date(2024, 3, 7), date_precision="day", format="pdf",
                stored_as_page=False, doc_id=f"{n:016x}", sha256=hashlib.sha256(PDF).hexdigest(),
                provenance="bank_site")
    return Document(**{**base, **kw})


def run(docs, to, pages, **kw):
    web = Web(pages)
    client = PoliteClient(Politeness(**kw), session=web, clock=web.time, sleep=web.sleep,
                          wall=web.time)
    return web, fetch.download(docs, to, client=client)


def index(to):
    return [json.loads(ln) for ln in (to / "index.jsonl").read_text("utf-8").splitlines()]


def files(to):
    return sorted(p.relative_to(to).as_posix() for p in to.rglob("*")
                  if p.is_file() and p.name != "index.jsonl")


def test_saved(tmp_path):
    _, [r] = run([doc()], tmp_path / "new", {U: Reply(body=PDF)})
    assert r.status == "saved" and r.file.read_bytes() == PDF
    name = "ecb/A3/2024/2024-03-07_minutes-of-march_0000000000000001.pdf"
    assert files(tmp_path / "new") == [name]
    [line] = index(tmp_path / "new")
    assert line["file"] == name and line["same_as_listed"] is True and line["got"] == "pdf"
    assert line["bytes"] == len(PDF) and line["url_used"] == U and line["fetched_at"].endswith("+00:00")
    assert line["title"] == "Minutes of March" and line["date"] == "2024-03-07"


# -- what counts as the document (spec 3.7) --------------------------------

@pytest.mark.parametrize("kw, reply, status, got, same", [
    (dict(), Reply(body=PDF, mime="application/octet-stream"), "saved", "pdf", True),
    (dict(sha256="0" * 64), Reply(body=PDF), "saved", "pdf", False),
    (dict(sha256=""), Reply(body=PDF), "saved", "pdf", None),
    (dict(), Reply(body=HTML, mime="text/html"), "failed", None, None),
    (dict(), Reply(body=PDF[:-10]), "failed", None, None),
    (dict(), Reply(body=b"%PDF-1 %%EOF"), "failed", None, None),
    (dict(url=PAGE, format="html", stored_as_page=True),
     Reply(body=HTML, mime="text/html"), "saved", "html", None),
    (dict(url=PAGE, format="html", stored_as_page=True),
     Reply(body=PDF, mime="text/html"), "saved", "pdf", None),
    (dict(url=PAGE, format="html", stored_as_page=True),
     Reply(body=b" \n", mime="text/html"), "failed", None, None),
    (dict(url=PAGE, format="html", stored_as_page=True),
     Reply(body=b"{}", mime="application/json"), "failed", None, None),
    (dict(url=PAGE), Reply(body=HTML, mime="text/html"), "failed", None, None),
    (dict(stored_as_page=True), Reply(body=HTML, mime="text/html"), "failed", None, None),
    (dict(url="https://www.riksbank.se/x.xlsx", format="xlsx"),
     Reply(body=b"PK..", mime="application/zip"), "saved", "xlsx", False),
    (dict(url="https://www.riksbank.se/x.xlsx", format="xlsx"),
     Reply(body=HTML, mime="text/html"), "failed", None, None)])
def test_content(tmp_path, kw, reply, status, got, same):
    d = doc(**kw)
    _, [r] = run([d], tmp_path, {d.url: reply})
    assert r.status == status, r.reason
    if status == "saved":
        [line] = index(tmp_path)
        assert (line["got"], line["same_as_listed"]) == (got, same)
        assert r.file.suffix == "." + got
    else:
        assert files(tmp_path) == [] and not (tmp_path / "index.jsonl").exists()


def test_the_harvester_settings_are_not_read(tmp_path, monkeypatch):
    monkeypatch.setenv("CB_PDF_REQUIRE_EOF", "0")
    _, [r] = run([doc()], tmp_path, {U: Reply(body=PDF[:-10])})
    assert r.status == "failed"


# -- links in order --------------------------------------------------------

B = "https://www.ecb.europa.eu/b.pdf"


@pytest.mark.parametrize("first", [Reply(404), Reply(403), Reply(body=HTML, mime="text/html")])
def test_next_link(tmp_path, first):
    _, [r] = run([doc(fallback_urls=(B,))], tmp_path, {U: first, B: Reply(body=PDF)})
    assert r.status == "saved" and index(tmp_path)[0]["url_used"] == B


def test_gone_only_when_every_link_is_dead(tmp_path):
    d = doc(fallback_urls=(B,))
    assert run([d], tmp_path, {U: Reply(404), B: Reply(410)})[1][0].status == "gone"
    assert run([d], tmp_path, {U: Reply(404), B: Reply(403)})[1][0].status == "failed"


def test_a_link_sent_to_a_page_names_the_page(tmp_path):
    _, [r] = run([doc()], tmp_path, {U: moved(PAGE), PAGE: Reply(body=HTML, mime="text/html")})
    assert r.status == "failed" and PAGE in r.reason


ECB = "https://www.ecb.europa.eu"


@pytest.mark.parametrize("asked, to, status", [
    ("/press/a.en.html", "/", "failed"),
    ("/press/a.en.html", "/press/", "failed"),
    ("/press/a.en.html", "/press/html/index.en.html", "failed"),
    ("/press/a.en.html", "/404.html", "failed"),
    ("/press/a.en.html", "/press/2024/a-new-name.en.html", "saved"),
    ("/press/a.en.html", "/press/a/", "saved"),
    # The document's own link looks like a section.
    ("/publications/mpr/mpr-2013-01/", "/publications/2013/01/mpr-2013-01/", "saved"),
    ("/pubs/ifdp/1997/587/default.htm", "/econres/ifdp/1997/587/default.htm", "saved"),
    ("/pubs/ifdp/1997/587/default.htm", "/pubs/ifdp/default.htm", "failed"),
    ("/publications/mpr/mpr-2013-01/", "/publications/", "failed"),
    ("/publications/mpr/mpr-2013-01/", "/", "failed"),
    ("/publications/mpr/mpr-2013-01/", "/error.html", "failed")])
def test_a_page_that_moved(tmp_path, asked, to, status):
    d = doc(url=ECB + asked, format="html", stored_as_page=True)
    _, [r] = run([d], tmp_path, {ECB + asked: moved(ECB + to),
                                 ECB + to: Reply(body=HTML, mime="text/html")})
    assert r.status == status and ECB + to in r.reason
    if status == "saved":
        assert index(tmp_path)[0]["redirected"] is True


def test_https_and_a_slash_are_not_a_move(tmp_path):
    asked = "http://www.boj.or.jp/en/index.htm/"
    to = "https://www.boj.or.jp/en/index.htm"
    d = doc(url=asked, format="html", stored_as_page=True)
    _, [r] = run([d], tmp_path, {asked: moved(to), to: Reply(body=HTML, mime="text/html")})
    assert (r.status, r.reason) == ("saved", "")
    assert index(tmp_path)[0]["redirected"] is False


def test_a_stopped_host_leaves_the_others(tmp_path):
    other = "https://www.bde.es/a.pdf"
    docs = [doc(1), doc(2), doc(3), doc(4, bank="es", url=other), doc(5)]
    web, res = run(docs, tmp_path, {U: Reply(403), other: Reply(body=PDF)},
                   max_consecutive_failures=2)
    assert [r.status for r in res] == ["failed", "failed", "not-tried", "saved", "not-tried"]
    assert web.urls().count(U) == 2 and "403" in res[2].reason


def test_a_stopped_host_does_not_hide_a_good_second_link(tmp_path):
    other = "https://www.bis.org/a.pdf"
    docs = [doc(1), doc(2, fallback_urls=(other,))]
    _, res = run(docs, tmp_path, {U: Reply(403), other: Reply(body=PDF)}, max_consecutive_failures=1)
    assert [r.status for r in res] == ["failed", "saved"]


# -- again, and after an accident ------------------------------------------

def test_the_same_command_again_asks_nothing(tmp_path):
    run([doc()], tmp_path, {U: Reply(body=PDF)})
    web, [r] = run([doc(title="Corrected title")], tmp_path, {})
    assert r.status == "present" and r.file.exists() and web.calls == []
    assert len(index(tmp_path)) == 1


@pytest.mark.parametrize("accident", ["deleted", "cut", "no index line", "last line torn"])
def test_repair(tmp_path, accident):
    _, [r] = run([doc()], tmp_path, {U: Reply(body=PDF)})
    ix = tmp_path / "index.jsonl"
    if accident == "deleted":
        r.file.unlink()
    elif accident == "cut":
        r.file.write_bytes(PDF[:50])
    elif accident == "no index line":
        ix.unlink()
    else:
        ix.write_bytes(ix.read_bytes()[:40])
    _, [again] = run([doc()], tmp_path, {U: Reply(body=PDF)})
    assert again.status == "saved" and again.file.read_bytes() == PDF
    _, [third] = run([doc()], tmp_path, {})
    assert third.status == "present" and len(files(tmp_path)) == 1


def test_a_damaged_line_in_the_middle_is_said(tmp_path, capsys):
    pages = {U: Reply(body=PDF)}
    run([doc(1), doc(2)], tmp_path, pages)
    ix = tmp_path / "index.jsonl"
    a, b = ix.read_text().splitlines()
    ix.write_text(f"{a[:30]}\n[]\n{b}\n")
    _, res = run([doc(1), doc(2)], tmp_path, pages)
    assert [r.status for r in res] == ["saved", "present"]
    err = capsys.readouterr().err
    assert "line 1" in err and "line 2" in err


def test_an_index_line_cannot_point_outside_the_folder(tmp_path):
    to = tmp_path / "docs"
    run([doc()], to, {U: Reply(body=PDF)})
    (tmp_path / "secret").write_bytes(PDF)
    line = index(to)[0]
    (to / "index.jsonl").write_text(json.dumps({**line, "file": "../secret"}) + "\n")
    _, [r] = run([doc()], to, {U: Reply(body=PDF)})
    assert r.status == "saved"


def test_interrupted_during_a_download(tmp_path):
    with pytest.raises(KeyboardInterrupt):
        run([doc()], tmp_path, {U: Reply(body=PDF[:9], breaks=KeyboardInterrupt())})
    assert files(tmp_path) == []


def test_parts_left_by_a_kill_are_removed(tmp_path):
    part = tmp_path / "ecb" / "A3" / "2024" / ".0000000000000001.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"half")
    run([doc()], tmp_path, {U: Reply(404)})
    assert files(tmp_path) == []


def test_a_full_disk_stops_the_run(tmp_path, monkeypatch):
    def full(*a):
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(fetch.os, "replace", full)
    with pytest.raises(OSError, match="No space"):
        run([doc(1), doc(2)], tmp_path, {U: Reply(body=PDF)})
    assert files(tmp_path) == []


# -- names and folders -----------------------------------------------------

@pytest.mark.parametrize("title, part", [
    ("", ""), ('CON: a/b\\c*?"<>|\x00\n..', "con-a-b-c"), ("Décision à l'été", "decision-a-l-ete"),
    ("金融政策", ""), ("a " * 200, "-".join("a" * 30)), ("../../etc/passwd", "etc-passwd")])
def test_names(title, part):
    name = fetch.file_name(doc(title=title), "pdf")
    middle = f"_{part}_" if part else "_"
    assert name == f"ecb/A3/2024/2024-03-07{middle}0000000000000001.pdf"


@pytest.mark.parametrize("kw, start", [
    (dict(date=None, date_precision=""), "ecb/A3/undated/undated_"),
    (dict(date_precision="month"), "ecb/A3/2024/2024-03_"),
    (dict(date_precision="year"), "ecb/A3/2024/2024_"),
    (dict(date=date(2015, 1, 1), date_precision="unstated"), "ecb/A3/2015/2015_"),
    (dict(date=date(2015, 3, 1), date_precision="unstated"), "ecb/A3/2015/2015-03_"),
    (dict(date=date(2015, 3, 2), date_precision="unstated"), "ecb/A3/2015/2015-03-02_")])
def test_a_name_never_gives_a_day_nobody_stated(kw, start):
    assert fetch.file_name(doc(**kw), "pdf").startswith(start)


def test_never_inside_the_package(tmp_path):
    inside = Path(cb_corpus.__file__).parent
    for to in (inside, inside / "library" / "docs"):
        with pytest.raises(ValueError, match="inside the installed package"):
            run([doc()], to, {})


def test_a_file_in_place_of_the_folder(tmp_path):
    (tmp_path / "f").write_text("")
    with pytest.raises(OSError):
        run([doc()], tmp_path / "f", {})


def test_public_names():
    for _ in range(2):
        assert library.download is fetch.download and callable(library.download)
    assert {n: getattr(library, n) for n in library.__all__}


def test_minimum_time():
    p = Politeness()
    assert fetch.minimum_seconds([], p) == 0
    one_host = [doc(1), doc(2), doc(3)]
    assert fetch.minimum_seconds(one_host, p) == 6           # robots.txt then three
    assert fetch.minimum_seconds([*one_host, doc(4, url="https://b.org/x")], p) == 8


def test_results_are_told_one_by_one(tmp_path):
    seen = []
    web = Web({U: Reply(body=PDF)})
    client = PoliteClient(session=web, clock=web.time, sleep=web.sleep)
    res = fetch.download([doc(1), doc(2)], tmp_path, client=client, on_result=seen.append)
    assert seen == res and dataclasses.is_dataclass(res[0])
