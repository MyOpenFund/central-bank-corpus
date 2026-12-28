"""TASK-74.1: the clean BIS speech document is printed locally, without network,
and Storage.save prints it (the fetched page stays at html_path)."""
from __future__ import annotations

import hashlib
import subprocess
from datetime import date
from pathlib import Path

import pytest

from cb_corpus import htmlpdf
from cb_corpus import storage as storage_mod
from cb_corpus.config import Config
from cb_corpus.htmlpdf import RenderRefused, render_local_html_to_pdf
from cb_corpus.models import DocRecord
from cb_corpus.sources.bis_speech_text import is_speech_text_document, speech_text_document
from cb_corpus.storage import ContentCheckFailed, Storage
from cb_corpus.taxonomy import DocType
from tests.conftest import FIXTURES, pdf_body

PAGE = (FIXTURES / "bis" / "speech_page_footnotes.html").read_bytes()
DOC = speech_text_document(PAGE, title="t", date_text="2026-10-19",
                           selector="article div.text__component", min_words=100)
SPEECH_URL = "https://www.bis.org/speeches/20261019-supervisory-modernisation-after-silicon-valley-bank"


# ---- htmlpdf.render_local_html_to_pdf ---------------------------------

def test_local_render_refuses_a_document_we_did_not_make(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(htmlpdf.subprocess, "run", lambda *a, **k: calls.append(a))
    with pytest.raises(RenderRefused):
        render_local_html_to_pdf(PAGE, tmp_path / "o.pdf", chrome="/bin/chrome")
    assert calls == []


def test_local_render_command_is_a_private_file_without_name_resolution(tmp_path, monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        url = cmd[-1]
        assert url.startswith("file://")
        src = Path(url[len("file://"):])
        seen["src_bytes"] = src.read_bytes()
        seen["cmd"] = cmd
        out = next(a for a in cmd if a.startswith("--print-to-pdf="))[len("--print-to-pdf="):]
        Path(out).write_bytes(pdf_body(b"%PDF-1.4 stub"))
    monkeypatch.setattr(htmlpdf.subprocess, "run", fake_run)
    out = tmp_path / "o.pdf"
    render_local_html_to_pdf(DOC, out, chrome="/bin/chrome")
    assert out.read_bytes().startswith(b"%PDF")
    assert seen["src_bytes"] == DOC
    assert "--host-resolver-rules=MAP * ~NOTFOUND" in seen["cmd"]
    assert "--no-sandbox" in seen["cmd"]
    assert "--no-pdf-header-footer" in seen["cmd"]
    src = Path(seen["cmd"][-1][len("file://"):])
    profile = next(a for a in seen["cmd"] if a.startswith("--user-data-dir="))
    assert Path(profile.split("=", 1)[1]).parent == src.parent   # fresh profile, same temp dir
    assert not src.exists()                       # temp dir removed afterwards


def test_local_render_timeout_is_a_runtime_error(tmp_path, monkeypatch):
    def fake_run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)
    monkeypatch.setattr(htmlpdf.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError):
        render_local_html_to_pdf(DOC, tmp_path / "o.pdf", chrome="/bin/chrome")


def test_local_render_without_output_is_a_runtime_error(tmp_path, monkeypatch):
    monkeypatch.setattr(htmlpdf.subprocess, "run", lambda *a, **k: None)
    with pytest.raises(RuntimeError):
        render_local_html_to_pdf(DOC, tmp_path / "o.pdf", chrome="/bin/chrome")


@pytest.mark.skipif(htmlpdf.find_chrome() is None, reason="no Chrome")
def test_real_chrome_prints_the_clean_document(tmp_path):
    out = tmp_path / "o.pdf"
    doc = speech_text_document(PAGE, title="Speaker: Title", date_text="2026-10-19",
                               selector="article div.text__component", min_words=100,
                               source_url=SPEECH_URL)
    render_local_html_to_pdf(doc, out, timeout=120)
    assert out.read_bytes().startswith(b"%PDF")
    import shutil
    if shutil.which("pdftotext") is None:
        pytest.skip("no pdftotext to read the PDF back")
    text = subprocess.run(["pdftotext", "-q", str(out), "-"], capture_output=True,
                          text=True, check=True).stdout
    assert "Speaker: Title" in text and "Silicon Valley Bank" in text
    assert "The views expressed here are my own" in text      # footnotes printed
    assert "Careers at the BIS" not in text                   # no menu
    assert "file:" not in text                                # no header/footer URL


def _files(root):
    raw = root / "raw"
    return sorted(p for p in raw.rglob("*") if p.is_file()) if raw.exists() else []


# ---- Storage.save ------------------------------------------------------

def _storage(tmp_path, monkeypatch, body, *, local_fails=False):
    st = Storage(Config(data_dir=tmp_path, html_to_pdf=True))
    st.fetcher.get_bytes = lambda url: (body, "text/html; charset=utf-8")
    st.fetcher.throttle = lambda url: None
    live, local = [], []

    def fake_live(url, output, **kw):
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(pdf_body(b"%PDF-1.4 live"))
        live.append(url)

    def fake_local(html, output, **kw):
        local.append(html)
        if local_fails:
            raise RuntimeError("Chrome failed")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(pdf_body(b"%PDF-1.4 local"))
    monkeypatch.setattr(storage_mod, "render_url_to_pdf", fake_live)
    monkeypatch.setattr(storage_mod, "render_local_html_to_pdf", fake_local)
    st.render_resolver = lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 0))]
    return st, live, local


def _speech(url=SPEECH_URL):
    return DocRecord(bank_code="us", doc_type=DocType.C1,
                     title="Michelle W Bowman: Supervisory modernisation after Silicon Valley Bank",
                     document_url=url, source_url=url, date=date(2026, 10, 19),
                     mime_type="text/html")


def test_save_keeps_the_page_and_prints_only_the_speech_text(tmp_path, monkeypatch):
    st, live, local = _storage(tmp_path, monkeypatch, PAGE)
    rec = _speech()
    assert st.save(rec) == "saved"
    assert live == [] and len(local) == 1
    printed = local[0]
    assert is_speech_text_document(printed)
    assert b"Careers at the BIS" not in printed
    assert b"Michelle W Bowman: Supervisory modernisation" in printed
    assert (b"<p>Speech by Ms Michelle W Bowman, Vice Chair for Supervision" in printed
            and b"Bangkok, 14 October 2026.</p>" in printed)      # the day it was given
    assert b"<p>Publication date given by BIS: 2026-10-19</p>" in printed      # not the day it was given
    assert ("Source: " + SPEECH_URL).encode() in printed
    # the fetched page itself is what html_path holds; sha256 is its digest
    assert st.cfg.resolve_stored_path(rec.html_path).read_bytes() == PAGE
    assert rec.mime_type == "application/pdf" and rec.local_path.endswith(".pdf")
    assert st.cfg.resolve_stored_path(rec.local_path).read_bytes().startswith(b"%PDF")
    assert rec.sha256 == hashlib.sha256(PAGE).hexdigest()
    pdf = st.cfg.resolve_stored_path(rec.local_path).read_bytes()
    assert rec.local_sha256 == hashlib.sha256(pdf).hexdigest() != rec.sha256


def test_failed_local_print_is_a_failed_download(tmp_path, monkeypatch):
    st, live, local = _storage(tmp_path, monkeypatch, PAGE, local_fails=True)
    rec = _speech()
    with pytest.raises(RuntimeError, match="BIS speech print failed"):
        st.save(rec)
    assert live == [] and len(local) == 1
    assert rec.doc_id not in st._ids
    assert _files(tmp_path) == []


def test_rendering_off_stores_the_page_as_before(tmp_path, monkeypatch):
    st, live, local = _storage(tmp_path, monkeypatch, PAGE)
    st.cfg.html_to_pdf = False
    rec = _speech()
    assert st.save(rec) == "saved"
    assert live == [] and local == []
    assert rec.mime_type == "text/html"


def test_page_without_speech_text_is_a_content_failure(tmp_path, monkeypatch):
    st, live, local = _storage(tmp_path, monkeypatch,
                               b"<html><body><nav>Careers at the BIS</nav></body></html>")
    rec = _speech()
    with pytest.raises(ContentCheckFailed, match="BIS speech text not found"):
        st.save(rec)
    assert live == [] and local == []
    assert st.content_rejected == 1
    assert rec.doc_id not in st._ids
    assert st.bis_text_missing == 1
    assert _files(tmp_path) == []


def test_other_html_still_rendered_from_the_live_url(tmp_path, monkeypatch):
    st, live, local = _storage(tmp_path, monkeypatch, b"<html><body>ECB account</body></html>")
    rec = DocRecord(bank_code="ecb", doc_type=DocType.A3, title="x",
                    document_url="https://www.ecb.europa.eu/x.en.html", date=date(2024, 1, 1))
    assert st.save(rec) == "saved"
    assert live == [rec.document_url] and local == []


def test_bis_speech_pdf_is_untouched(tmp_path, monkeypatch):
    st, live, local = _storage(tmp_path, monkeypatch, b"")
    st.fetcher.get_bytes = lambda url: (pdf_body(b"%PDF-1.4 speech"), "application/pdf")
    rec = _speech(SPEECH_URL + ".pdf")
    rec.mime_type = "application/pdf"
    assert st.save(rec) == "saved"
    assert live == [] and local == [] and rec.html_path is None
