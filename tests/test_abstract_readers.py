"""TASK-175: existing readers on swapped rows, and the D1 guard of
convert-html / retry-html."""
from __future__ import annotations

from cb_corpus import convert, retry_html
from cb_corpus.orphans import sweep_orphans
from cb_corpus.pdf_audit import audit_pdfs
from cb_corpus.storage import iter_manifest_rows
from tests.test_replace_artifact_swap import (PAPER_LINE, PDF, RAW, Fetch, _evidence, _fake_renderer,
                                              _plan, _row, _run, _setup)


def _swapped(tmp_path):
    cfg = _setup(tmp_path, [_row(), _row("r2", extra={"local_path": "raw/us/D1/2005/r2.html"})])
    ev = _evidence(tmp_path, cfg)
    plan = _plan(tmp_path, [PAPER_LINE, ["r2", "render-page", "https://r.example/p", "x"]])
    _run(cfg, plan, write=True, fetch=Fetch({RAW: PDF}), evidence=ev,
         renderer=_fake_renderer({"https://r.example/p": "page"}))
    return cfg


def test_pdf_audit_sees_paper_as_plain_pdf_and_render_as_rendered(tmp_path):
    cfg = _swapped(tmp_path)
    s = audit_pdfs(cfg, csv_path=str(tmp_path / "a.csv"))
    assert s.rows_checked == 2 and s.ok == 2 and s.failing == 0


def test_sweep_orphans_leaves_abstract_and_rendering(tmp_path):
    cfg = _swapped(tmp_path)
    s = sweep_orphans(cfg, move=False, report_path=tmp_path / "sweep.jsonl")
    assert s.files_seen == 4 and s.orphans == 0      # stems are doc_ids; stale copies moved
    assert (cfg.data_dir / "raw/us/D1/2005/d1.html").exists()


def _html_d1(tmp_path, doc_type="D1"):
    return _setup(tmp_path, [_row(extra={"doc_type": doc_type, "html_path": None})])


def test_convert_html_skips_d1_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr(convert, "find_chrome", lambda: "/bin/chrome")
    cfg = _html_d1(tmp_path)
    counts = convert.convert_existing(cfg, dry_run=True)
    assert counts.get("skip-doctype") == 1
    counts = convert.convert_existing(cfg, dry_run=True, skip_doctypes=())
    assert not counts.get("skip-doctype")


def test_retry_html_skips_d1_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr(retry_html, "find_chrome", lambda: "/bin/chrome")
    cfg = _html_d1(tmp_path)
    counts = retry_html.retry_failed(cfg)
    assert counts.get("skip-doctype") == 1
    (row,) = list(iter_manifest_rows(cfg))
    assert row["mime_type"] == "text/html"


def test_cli_skip_doctypes(monkeypatch):
    from cb_corpus import cli
    seen = {}
    monkeypatch.setattr(cli, "convert_existing", lambda **k: seen.setdefault("c", k) or {})
    monkeypatch.setattr(cli, "retry_failed", lambda **k: seen.setdefault("r", k) or {})
    cli.main(["convert-html", "--dry-run"])
    cli.main(["retry-html", "--skip-doctypes", ""])
    assert seen["c"]["skip_doctypes"] == ("D1",) and seen["r"]["skip_doctypes"] == ()
