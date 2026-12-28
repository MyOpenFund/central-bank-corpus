"""TASK-74.1: `bis-speech-text` re-prints stored HTML-only BIS speeches from
their speech text, offline; and convert-html / retry-html never print such
a row from the live page."""
from __future__ import annotations

import hashlib
import json

import pytest

from cb_corpus import bis_speech_text_migrate as mig
from cb_corpus import convert, retry_html
from cb_corpus import storage as storage_mod
from cb_corpus.cli import main
from cb_corpus.config import Config
from cb_corpus.storage import iter_manifest_rows
from tests.conftest import FIXTURES, pdf_body

PAGE = (FIXTURES / "bis" / "speech_page_footnotes.html").read_bytes()
S = "https://www.bis.org/speeches/"
MENU_PDF = pdf_body(b"%PDF-1.4 live print with the site menu")


def _row(doc_id, url, *, mime="application/pdf", html_name=None):
    html_name = html_name or doc_id
    return {"corpus": "central-bank", "source_code": "us", "doc_type": "C1",
            "title": f"Speaker: {doc_id}", "document_url": url, "source_url": url,
            "date": "2026-10-19", "language": "en", "provenance": "bis_index",
            "mime_type": mime, "sha256": "0" * 64,
            "local_path": (f"raw/us/C1/2026/{doc_id}.pdf" if mime == "application/pdf"
                           else f"raw/us/C1/2026/{html_name}.html"),
            "html_path": f"raw/us/C1/2026/{html_name}.html",
            "date_precision": "day", "date_source": "bank_site", "repec_handle": "",
            "alt_urls": [], "doc_id": doc_id}


def _setup(tmp_path, rows, pages):
    cfg = Config(data_dir=tmp_path)
    for r in rows:                      # a stored page's row carries its digest
        if r["doc_id"] in pages:
            r["sha256"] = hashlib.sha256(pages[r["doc_id"]]).hexdigest()
    (tmp_path / "manifest").mkdir(parents=True, exist_ok=True)
    (tmp_path / "manifest" / "us.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows))
    d = tmp_path / "raw" / "us" / "C1" / "2026"
    d.mkdir(parents=True, exist_ok=True)
    for name, body in pages.items():
        (d / f"{name}.html").write_bytes(body)
        (d / f"{name}.pdf").write_bytes(MENU_PDF)
    return cfg, d


@pytest.fixture
def printer(monkeypatch):
    class Printed(list):
        pass
    printed = Printed()
    state = {"fail": False}

    def fake_local(html, output, **kw):
        if state["fail"]:
            raise RuntimeError("Chrome died")
        printed.append(html)
        output.write_bytes(pdf_body(b"%PDF-1.4 speech text " + str(len(printed)).encode()))
    monkeypatch.setattr(storage_mod, "render_local_html_to_pdf", fake_local)
    monkeypatch.setattr(mig, "find_chrome", lambda: "/bin/chrome")
    printed.state = state
    return printed


def _three(tmp_path):
    rows = [_row("aaaa000000000001", S + "20261019-good"),
            _row("aaaa000000000002", S + "20261019-notext"),
            _row("aaaa000000000003", S + "20261019-gone"),
            _row("aaaa000000000004", S + "20261019-good.pdf"),        # a PDF speech: not ours
            dict(_row("aaaa000000000005", S + "20261019-a3"), doc_type="A3")]
    cfg, d = _setup(tmp_path, rows, {"aaaa000000000001": PAGE,
                                     "aaaa000000000002": b"<html><nav>menu</nav></html>",
                                     "aaaa000000000004": PAGE, "aaaa000000000005": PAGE})
    return cfg, d


def test_dry_run_writes_nothing(tmp_path, printer, capsys):
    cfg, d = _three(tmp_path)
    before = {p.name: p.read_bytes() for p in d.iterdir()}
    counts = mig.migrate_speech_text(cfg, write=False)
    assert counts == {"converted": 0, "would-convert": 1, "no-text": 1, "missing": 1, "error": 0,
                      "skip-replaced": 0, "no-occasion": 0}
    assert {p.name: p.read_bytes() for p in d.iterdir()} == before
    assert printer == []
    out = capsys.readouterr()
    assert out.out.startswith("aaaa000000000001 ")           # doc_id and word count
    assert "no-text aaaa000000000002" in out.err and "missing aaaa000000000003" in out.err
    assert not (cfg.reports_dir / mig.REPORT_NAME).exists()


def test_write_reprints_from_the_stored_page_and_reports(tmp_path, printer):
    cfg, d = _three(tmp_path)
    counts = mig.migrate_speech_text(cfg, write=True)
    assert counts["converted"] == 1 and counts["no-text"] == 1 and counts["missing"] == 1
    assert mig.exit_code(counts) == 3
    assert len(printer) == 1 and b"Careers at the BIS" not in printer[0]
    assert (d / "aaaa000000000001.pdf").read_bytes() != MENU_PDF      # replaced
    assert (d / "aaaa000000000001.html").read_bytes() == PAGE         # page kept
    assert (d / "aaaa000000000002.pdf").read_bytes() == MENU_PDF      # no-text: untouched
    assert (d / "aaaa000000000004.pdf").read_bytes() == MENU_PDF      # PDF speech: not ours
    (line,) = (cfg.reports_dir / mig.REPORT_NAME).read_text().splitlines()
    rep = json.loads(line)
    assert rep["doc_id"] == "aaaa000000000001" and len(rep["pdf_sha256"]) == 64
    # second run: same rows again, one more report line (consumer: last per doc_id)
    mig.migrate_speech_text(cfg, write=True)
    assert len((cfg.reports_dir / mig.REPORT_NAME).read_text().splitlines()) == 2


def test_reprint_refreshes_the_hash_of_the_pdf(tmp_path, printer):
    old = hashlib.sha256(MENU_PDF).hexdigest()
    cfg, d = _setup(tmp_path, [dict(_row("aaaa000000000001", S + "20261019-good"),
                                    local_sha256=old)], {"aaaa000000000001": PAGE})
    for _ in range(2):                                    # each print gives other bytes
        mig.migrate_speech_text(cfg, write=True)
        (row,) = iter_manifest_rows(cfg)
        found = hashlib.sha256((d / "aaaa000000000001.pdf").read_bytes()).hexdigest()
        assert row["local_sha256"] == found != old
        assert row["sha256"] == hashlib.sha256(PAGE).hexdigest()
        old = found


def test_reprint_that_cannot_be_read_back_drops_the_old_hash(tmp_path, printer, monkeypatch):
    cfg, d = _setup(tmp_path, [dict(_row("aaaa000000000001", S + "20261019-good"),
                                    local_sha256="ab" * 32)], {"aaaa000000000001": PAGE})
    real = mig.print_bis_speech

    def print_then_lose(page, pdf_path, *a, **k):
        out = real(page, pdf_path, *a, **k)
        pdf_path.unlink()
        return out
    monkeypatch.setattr(mig, "print_bis_speech", print_then_lose)
    mig.migrate_speech_text(cfg, write=True)
    (row,) = iter_manifest_rows(cfg)
    assert "local_sha256" not in row
    (line,) = (cfg.reports_dir / mig.REPORT_NAME).read_text().splitlines()
    assert json.loads(line)["pdf_sha256"] is None


def test_failed_print_leaves_pdf_and_row_untouched(tmp_path, printer):
    cfg, d = _setup(tmp_path, [_row("aaaa000000000001", S + "20261019-good")],
                    {"aaaa000000000001": PAGE})
    rows_before = (tmp_path / "manifest" / "us.jsonl").read_text()
    printer.state["fail"] = True
    counts = mig.migrate_speech_text(cfg, write=True)
    assert counts["error"] == 1 and mig.exit_code(counts) == 3
    assert (d / "aaaa000000000001.pdf").read_bytes() == MENU_PDF
    assert (tmp_path / "manifest" / "us.jsonl").read_text() == rows_before
    assert not (cfg.reports_dir / mig.REPORT_NAME).exists()


def test_html_row_is_pointed_at_the_new_pdf(tmp_path, printer):
    cfg, d = _setup(tmp_path, [_row("aaaa000000000001", S + "20261019-good", mime="text/html")],
                    {"aaaa000000000001": PAGE})
    (d / "aaaa000000000001.pdf").unlink()
    counts = mig.migrate_speech_text(cfg, write=True)
    assert counts["converted"] == 1 and mig.exit_code(counts) == 0
    (row,) = list(iter_manifest_rows(cfg))
    assert row["mime_type"] == "application/pdf"
    assert row["local_path"] == "raw/us/C1/2026/aaaa000000000001.pdf"
    assert (d / "aaaa000000000001.pdf").read_bytes().startswith(b"%PDF")


def test_write_without_chrome_fails_fast(tmp_path, monkeypatch):
    cfg, _ = _three(tmp_path)
    monkeypatch.setattr(mig, "find_chrome", lambda: None)
    with pytest.raises(RuntimeError):
        mig.migrate_speech_text(cfg, write=True)


def test_cli_exit_codes(tmp_path, printer, monkeypatch, capsys):
    cfg, _ = _setup(tmp_path, [_row("aaaa000000000001", S + "20261019-good")],
                    {"aaaa000000000001": PAGE})
    monkeypatch.setattr(mig, "Config", lambda: cfg)
    assert main(["bis-speech-text"]) == 0
    cfg2, _ = _three(tmp_path / "b")
    monkeypatch.setattr(mig, "Config", lambda: cfg2)
    assert main(["bis-speech-text", "--write"]) == 3


# ---- convert-html / retry-html ----------------------------------------

def _html_row(tmp_path, page):
    cfg, d = _setup(tmp_path, [_row("aaaa000000000001", S + "20261019-good", mime="text/html")],
                    {"aaaa000000000001": page})
    (d / "aaaa000000000001.pdf").write_bytes(MENU_PDF)   # an old live print lying there
    return cfg, d


def _no_live(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("the live page must not be printed")
    monkeypatch.setattr(convert, "render_url_to_pdf", boom)
    monkeypatch.setattr(convert, "render_allowed", boom)
    monkeypatch.setattr(retry_html, "chrome_print_to_pdf", boom)
    monkeypatch.setattr(retry_html, "render_allowed", boom)
    monkeypatch.setattr(convert, "find_chrome", lambda: "/bin/chrome")
    monkeypatch.setattr(retry_html, "find_chrome", lambda: "/bin/chrome")


def test_convert_html_prints_a_bis_speech_offline(tmp_path, printer, monkeypatch):
    _no_live(monkeypatch)
    cfg, d = _html_row(tmp_path, PAGE)
    counts = convert.convert_existing(cfg)
    assert counts.get("converted") == 1 and len(printer) == 1
    (row,) = list(iter_manifest_rows(cfg))
    assert row["mime_type"] == "application/pdf"
    pdf = (d / "aaaa000000000001.pdf").read_bytes()
    assert pdf != MENU_PDF
    assert row["local_sha256"] == hashlib.sha256(pdf).hexdigest()
    assert row["sha256"] == hashlib.sha256(PAGE).hexdigest()


def test_convert_html_no_text_leaves_the_row(tmp_path, printer, monkeypatch):
    _no_live(monkeypatch)
    cfg, d = _html_row(tmp_path, b"<html><nav>menu</nav></html>")
    counts = convert.convert_existing(cfg)
    assert counts.get("no-text") == 1
    (row,) = list(iter_manifest_rows(cfg))
    assert row["mime_type"] == "text/html"


def test_retry_html_prints_offline_and_does_not_adopt_the_old_pdf(tmp_path, printer, monkeypatch):
    _no_live(monkeypatch)
    cfg, d = _html_row(tmp_path, PAGE)
    counts = retry_html.retry_failed(cfg)
    assert counts.get("recovered") == 1 and not counts.get("already-pdf")
    assert len(printer) == 1
    assert (d / "aaaa000000000001.pdf").read_bytes() != MENU_PDF
    (row,) = list(iter_manifest_rows(cfg))
    assert row["mime_type"] == "application/pdf"


def test_row_predicate_takes_a_doctype_or_its_manifest_code():
    from cb_corpus.storage import is_bis_speech_row
    from cb_corpus.taxonomy import DocType
    u = S + "20261019-good"
    assert is_bis_speech_row("C1", u) and is_bis_speech_row(DocType.C1, u)
    assert not is_bis_speech_row("A3", u) and not is_bis_speech_row(DocType.C1, u + ".pdf")


def test_a_replaced_artifact_is_left_alone(tmp_path, printer):
    """replace-artifact puts a real PDF at local_path and its digest in sha256,
    keeping html_path: that row is not a printed page any more."""
    rows = [_row("aaaa000000000001", S + "20261019-good")]
    cfg, d = _setup(tmp_path, rows, {"aaaa000000000001": PAGE})
    text = (tmp_path / "manifest" / "us.jsonl").read_text()
    row = json.loads(text)
    row["sha256"] = "f" * 64
    row["artifact_replaced"] = [{"at": "2026-12-01T00:00:00+00:00", "from_url": "u"}]
    (tmp_path / "manifest" / "us.jsonl").write_text(json.dumps(row) + "\n")
    assert mig.migrate_speech_text(cfg, write=False)["skip-replaced"] == 1
    counts = mig.migrate_speech_text(cfg, write=True)
    assert counts["skip-replaced"] == 1 and counts["converted"] == 0
    assert mig.exit_code(counts) == 0 and printer == []
    assert (d / "aaaa000000000001.pdf").read_bytes() == MENU_PDF


def test_report_line_is_written_as_each_row_is_done(tmp_path, printer, monkeypatch):
    rows = [_row("aaaa000000000001", S + "20261019-good"),
            _row("aaaa000000000002", S + "20261019-good2")]
    cfg, d = _setup(tmp_path, rows, {"aaaa000000000001": PAGE, "aaaa000000000002": PAGE})
    real = mig.print_bis_speech
    calls = []

    def second_kills(*a, **k):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(*a, **k)
    monkeypatch.setattr(mig, "print_bis_speech", second_kills)
    with pytest.raises(KeyboardInterrupt):
        mig.migrate_speech_text(cfg, write=True)
    (line,) = (cfg.reports_dir / mig.REPORT_NAME).read_text().splitlines()
    assert json.loads(line)["doc_id"] == "aaaa000000000001"


def test_a_page_that_no_longer_matches_its_digest_is_an_error(tmp_path, printer):
    cfg, d = _setup(tmp_path, [_row("aaaa000000000001", S + "20261019-good")],
                    {"aaaa000000000001": PAGE})
    (d / "aaaa000000000001.html").write_bytes(PAGE[:-200])      # truncated on disk
    counts = mig.migrate_speech_text(cfg, write=True)
    assert counts["error"] == 1 and mig.exit_code(counts) == 3 and printer == []


def test_pages_without_the_occasion_line_are_converted_and_counted(tmp_path, printer, capsys):
    bare = PAGE.replace(b'class="fs-4"', b'class="fs-5"')       # the template changed
    assert bare != PAGE
    cfg, d = _setup(tmp_path, [_row("aaaa000000000001", S + "20261019-good"),
                               _row("aaaa000000000002", S + "20261019-bare"),
                               _row("aaaa000000000003", S + "20261019-notext")],
                    {"aaaa000000000001": PAGE, "aaaa000000000002": bare,
                     "aaaa000000000003": b"<html><nav>menu</nav></html>"})
    dry = mig.migrate_speech_text(cfg, write=False)
    assert dry["would-convert"] == 2 and dry["no-text"] == 1 and dry["no-occasion"] == 1
    assert "no-occasion aaaa000000000002" in capsys.readouterr().err
    counts = mig.migrate_speech_text(cfg, write=True)
    assert counts["converted"] == 2 and counts["no-text"] == 1 and counts["no-occasion"] == 1
    assert "no-occasion aaaa000000000002" in capsys.readouterr().err
    assert b"Bangkok, 14 October 2026.</p>" in printer[0]
    assert b"Bangkok, 14 October 2026" not in printer[1] and b"Silicon Valley Bank" in printer[1]


def test_no_occasion_is_in_the_summary_and_not_a_failure(tmp_path, printer, monkeypatch, capsys):
    cfg, _ = _setup(tmp_path, [_row("aaaa000000000001", S + "20261019-bare")],
                    {"aaaa000000000001": PAGE.replace(b'class="fs-4"', b'class="fs-5"')})
    monkeypatch.setattr(mig, "Config", lambda: cfg)
    for argv in (["bis-speech-text"], ["bis-speech-text", "--write"]):
        assert main(argv) == 0
        assert "'no-occasion': 1" in capsys.readouterr().out
