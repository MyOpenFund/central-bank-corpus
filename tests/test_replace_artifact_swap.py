"""TASK-175: replace-artifact `paper`, `render-page`, `render-sections` (spec §7)."""
from __future__ import annotations

import csv
import hashlib
import io
import json

import pytest

from cb_corpus import replace_artifact as ra
from cb_corpus.config import Config
from cb_corpus.storage import is_stampable_owner, iter_manifest_rows
from tests.abstract_pdf_helpers import make_pdf

NOW = "2026-12-28T10:00:00Z"
PAP = "https://www.federalreserve.gov/pubs/feds/2005/200533/200533pap.pdf"
RAW = "https://web.archive.org/web/20050801000000id_/" + PAP
ABS = "http://www.federalreserve.gov/pubs/feds/2005/200533/200533abs.html"


def sha(b):
    return hashlib.sha256(b).hexdigest()


PDF = make_pdf([["2005-33", "An arbitrage-free term structure model"]])
HTML = b"<html>abstract page of 2005-33</html>"
STALE = b"<html>an older copy of the abstract</html>"


class Fetch:
    """get_bytes: url -> bytes | Exception; records calls."""

    def __init__(self, bodies=None):
        self.bodies, self.calls, self.renders = dict(bodies or {}), [], []

    def get_bytes(self, url):
        self.calls.append(url)
        b = self.bodies.get(url)
        if b is None:
            raise RuntimeError(f"404 {url}")
        if isinstance(b, Exception):
            raise b
        return b, "application/pdf"

    def before_render(self, url):
        self.renders.append(url)


def _row(doc_id="d1", *, bank="us", html_path=True, document_url=ABS, extra=None):
    row = {"doc_id": doc_id, "corpus": "central-bank", "source_code": bank, "doc_type": "D1",
           "title": "T", "document_url": document_url, "alt_urls": [], "mime_type": "text/html",
           "source_url": "https://ideas.repec.org/p/fip/fedgfe/2005-33.html",
           "date": "2005-07-01", "date_precision": "month", "date_source": "repec", "year": 2005,
           "sha256": sha(HTML), "local_path": f"raw/{bank}/D1/2005/{doc_id}.html"}
    if html_path:
        row["html_path"] = f"raw/{bank}/D1/2005/{doc_id}-old.html"
    row.update(extra or {})
    return row


def _setup(tmp_path, rows, files=None):
    cfg = Config(data_dir=tmp_path / "data")
    cfg.manifest_dir.mkdir(parents=True, exist_ok=True)
    by = {}
    for r in rows:
        by.setdefault(r["source_code"], []).append(r)
        if r.get("mime_type") == "text/html":
            p = cfg.data_dir / r["local_path"]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(HTML)
            if r.get("html_path"):
                (cfg.data_dir / r["html_path"]).write_bytes(STALE)
    for rel, body in (files or {}).items():
        p = cfg.data_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body)
    for bank, rs in by.items():
        cfg.manifest_file(bank).write_text("".join(json.dumps(r) + "\n" for r in rs))
    return cfg


def _plan(tmp_path, lines):
    p = tmp_path / "plan.csv"
    with p.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["doc_id", "action", "candidates", "note"])
        w.writerows(lines)
    return p


def _evidence(tmp_path, cfg, doc_id="d1", **over):
    row = {r["doc_id"]: r for r in iter_manifest_rows(cfg)}[doc_id]
    ev = {"doc_id": doc_id, "action": "paper", "sha256": sha(PDF), "winning_url": RAW,
          "original_url": PAP, "captured_at": "2005-08-01T00:00:00Z", "capture_lag_days": 31,
          "reference_date": row["date"],
          "revision_possible": False, "row_sha256": row["sha256"],
          "row_local_path": row["local_path"], **over}
    p = tmp_path / "ev.jsonl"
    with p.open("a") as fh:
        fh.write(json.dumps(ev) + "\n")
    return p


def _run(cfg, plan, *, write, fetch=None, evidence=None, cache=None, renderer=None):
    return ra.replace_artifacts(cfg, plan, write=write, csv_path=cfg.reports_dir / "r.csv",
                                now=NOW, evidence_path=evidence, cache_dir=cache,
                                polite=fetch or Fetch(), renderer=renderer)


def _rows(cfg):
    return {r["doc_id"]: r for r in iter_manifest_rows(cfg)}


def _one(summary, doc_id="d1"):
    return next(r for r in summary.rows if r["doc_id"] == doc_id)


def _tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file() and not p.name.endswith(".lock")}


PAPER_LINE = ["d1", "paper", f"{RAW} sha256:{sha(PDF)}", "TASK-175 paper"]


# -- paper ------------------------------------------------------------------------

def test_paper_swap_row_shape(tmp_path):
    cfg = _setup(tmp_path, [_row(extra={"alt_urls": ["https://x.example/old.pdf"],
                                        "local_sha256": "ab" * 32})])
    ev = _evidence(tmp_path, cfg)
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: PDF}),
             evidence=ev)
    assert _one(s)["outcome"] == "swapped"
    row = _rows(cfg)["d1"]
    assert row["local_path"] == "raw/us/D1/2005/d1.pdf"
    assert row["mime_type"] == "application/pdf" and row["sha256"] == sha(PDF)
    assert "local_sha256" not in row                    # sha256 is the file's
    assert "html_path" not in row and row["abstract_path"] == "raw/us/D1/2005/d1.html"
    assert row["artifact_origin"] == "paper" and row["artifact_url"] == PAP
    assert row["artifact_captured_at"] == "2005-08-01T00:00:00Z"
    assert row["capture_lag_days"] == 31 and row["revision_possible"] is False
    assert row["alt_urls"][0] == PAP
    assert row["date"] == "2005-07-01" and row["date_source"] == "repec"
    entry = row["artifact_replaced"][-1]
    assert entry == {"at": NOW, "action": "paper", "from_url": RAW,
                     "previous_sha256": sha(HTML), "previous_local_path": "raw/us/D1/2005/d1.html",
                     "previous_html_path": "raw/us/D1/2005/d1-old.html",
                     "previous_mime_type": "text/html", "to_local_path": "raw/us/D1/2005/d1.pdf",
                     "to_sha256": sha(PDF), "note": "TASK-175 paper"}
    assert (cfg.data_dir / "raw/us/D1/2005/d1.pdf").read_bytes() == PDF
    assert (cfg.data_dir / "raw/us/D1/2005/d1.html").read_bytes() == HTML
    assert not (cfg.data_dir / "raw/us/D1/2005/d1-old.html").exists()
    assert (cfg.data_dir / "raw_orphans/us/D1/2005/d1-old.html").read_bytes() == STALE
    assert is_stampable_owner(row, cfg)


def test_paper_from_cache_no_fetch(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / f"{sha(PDF)}.pdf").write_bytes(PDF)
    f = Fetch()
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=f,
             evidence=_evidence(tmp_path, cfg), cache=cache)
    assert _one(s)["outcome"] == "swapped" and f.calls == []


def test_paper_changed_since_plan(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    before = _tree(cfg.data_dir)
    other = make_pdf([["2005-33", "something else"]])
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: other}),
             evidence=_evidence(tmp_path, cfg))
    assert _one(s)["outcome"] == "changed-since-plan"
    assert {k: v for k, v in _tree(cfg.data_dir).items() if not k.startswith("reports/")} == before


def test_row_changed_since_plan(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    ev = _evidence(tmp_path, cfg, row_sha256="0" * 64)
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: PDF}), evidence=ev)
    assert _one(s)["outcome"] == "row-changed-since-plan"
    assert _rows(cfg)["d1"]["mime_type"] == "text/html"


def test_row_changed_under_lock(tmp_path, monkeypatch):
    cfg = _setup(tmp_path, [_row()])
    real = ra.merge_rows_locked

    def sneaky(cfg_, merges):
        for bank, fns in merges.items():
            for doc_id in list(fns):
                inner = fns[doc_id]
                fns[doc_id] = lambda r, inner=inner: inner({**r, "sha256": "f" * 64})
        return real(cfg_, merges)

    monkeypatch.setattr(ra, "merge_rows_locked", sneaky)
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: PDF}),
             evidence=_evidence(tmp_path, cfg))
    assert _one(s)["outcome"] == "row-changed-since-plan"
    assert _rows(cfg)["d1"]["mime_type"] == "text/html"


def test_html_file_not_matching_row_sha_is_error(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    (cfg.data_dir / "raw/us/D1/2005/d1.html").write_bytes(b"other")
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: PDF}),
             evidence=_evidence(tmp_path, cfg))
    assert _one(s)["outcome"] == "error" and "hash" in _one(s)["error"]


def test_stale_evidence_refused(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    ev = _evidence(tmp_path, cfg, sha256="1" * 64)
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: PDF}), evidence=ev)
    assert _one(s)["outcome"] == "error" and "evidence-mismatch" in _one(s)["error"]


def test_missing_evidence_for_paper_is_planerror(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    with pytest.raises(ra.PlanError):
        _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=False)


def test_paper_sha_owned_elsewhere_at_write(tmp_path):
    owner = _row("own", html_path=False, extra={"mime_type": "application/pdf",
                                                "sha256": sha(PDF),
                                                "local_path": "raw/us/D1/2005/own.pdf"})
    cfg = _setup(tmp_path, [_row(), owner], files={"raw/us/D1/2005/own.pdf": PDF})
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: PDF}),
             evidence=_evidence(tmp_path, cfg))
    assert _one(s)["outcome"] == "duplicate-of:own"


def test_rerun_after_write_is_already_fixed(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    ev, plan = _evidence(tmp_path, cfg), _plan(tmp_path, [PAPER_LINE])
    _run(cfg, plan, write=True, fetch=Fetch({RAW: PDF}), evidence=ev)
    s = _run(cfg, plan, write=True, fetch=Fetch(), evidence=ev)
    assert _one(s)["outcome"] == "already-fixed"


def test_killed_after_file_before_row(tmp_path):
    cfg = _setup(tmp_path, [_row()], files={"raw/us/D1/2005/d1.pdf": PDF})
    f = Fetch()
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=f,
             evidence=_evidence(tmp_path, cfg))
    assert _one(s)["outcome"] == "swapped" and f.calls == []     # adopted, not fetched
    assert _rows(cfg)["d1"]["local_path"] == "raw/us/D1/2005/d1.pdf"


def test_killed_after_row_before_orphan_move(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    ev, plan = _evidence(tmp_path, cfg), _plan(tmp_path, [PAPER_LINE])
    _run(cfg, plan, write=True, fetch=Fetch({RAW: PDF}), evidence=ev)
    # put the stale file back, as if the move had not happened
    (cfg.data_dir / "raw_orphans/us/D1/2005/d1-old.html").rename(
        cfg.data_dir / "raw/us/D1/2005/d1-old.html")
    s = _run(cfg, plan, write=True, fetch=Fetch(), evidence=ev)
    assert _one(s)["outcome"] == "already-fixed"
    assert not (cfg.data_dir / "raw/us/D1/2005/d1-old.html").exists()


def test_orphan_pdf_with_other_bytes_is_overwritten(tmp_path):
    cfg = _setup(tmp_path, [_row()], files={"raw/us/D1/2005/d1.pdf": b"%PDF-partial"})
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: PDF}),
             evidence=_evidence(tmp_path, cfg))
    assert _one(s)["outcome"] == "swapped"
    assert (cfg.data_dir / "raw/us/D1/2005/d1.pdf").read_bytes() == PDF


def test_new_path_used_by_other_row_is_error(tmp_path):
    other = _row("o2", html_path=False, extra={"mime_type": "application/pdf",
                                               "sha256": sha(b"x" * 2000),
                                               "local_path": "raw/us/D1/2005/d1.pdf"})
    cfg = _setup(tmp_path, [_row(), other], files={"raw/us/D1/2005/d1.pdf": b"x" * 2000})
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: PDF}),
             evidence=_evidence(tmp_path, cfg))
    assert _one(s)["outcome"] == "error" and "o2" in _one(s)["error"]


def test_stale_html_path_shared_is_left(tmp_path):
    sharer = _row("s2", html_path=False, extra={"local_path": "raw/us/D1/2005/d1-old.html",
                                                "sha256": sha(STALE)})
    cfg = _setup(tmp_path, [_row(), sharer])
    (cfg.data_dir / "raw/us/D1/2005/d1-old.html").write_bytes(STALE)
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: PDF}),
             evidence=_evidence(tmp_path, cfg))
    assert _one(s)["outcome"] == "swapped"
    assert (cfg.data_dir / "raw/us/D1/2005/d1-old.html").exists()


def test_stale_html_path_absent_is_fine(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    (cfg.data_dir / "raw/us/D1/2005/d1-old.html").unlink()
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: PDF}),
             evidence=_evidence(tmp_path, cfg))
    assert _one(s)["outcome"] == "swapped"


def test_dry_run_writes_nothing(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    before = _tree(cfg.data_dir)
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=False, fetch=Fetch({RAW: PDF}),
             evidence=_evidence(tmp_path, cfg))
    assert _one(s)["outcome"] == "would-swap"
    assert {k: v for k, v in _tree(cfg.data_dir).items() if not k.startswith("reports/")} == \
        {k: v for k, v in before.items() if not k.startswith("reports/")}


def test_retire_onto_fresh_paper_row_and_dry_run_twins(tmp_path):
    twin = _row("t2")
    cfg = _setup(tmp_path, [_row(), twin])
    ev = _evidence(tmp_path, cfg)
    plan = _plan(tmp_path, [PAPER_LINE, ["t2", "retire", "duplicate-of:d1", "TASK-175 twin"]])
    dry = _run(cfg, plan, write=False, fetch=Fetch({RAW: PDF}), evidence=ev)
    assert _one(dry, "t2")["outcome"] == "would-retire"
    s = _run(cfg, plan, write=True, fetch=Fetch({RAW: PDF}), evidence=ev)
    assert _one(s, "d1")["outcome"] == "swapped" and _one(s, "t2")["outcome"] == "retired"
    rows = _rows(cfg)
    assert "t2" not in rows and rows["d1"]["retired_duplicates"][0]["doc_id"] == "t2"


def test_retire_of_paper_row_moves_abstract(tmp_path):
    owner = _row("own", html_path=False, extra={"mime_type": "application/pdf",
                                                "sha256": sha(PDF + b"0"),
                                                "local_path": "raw/us/D1/2005/own.pdf"})
    cfg = _setup(tmp_path, [_row(), owner], files={"raw/us/D1/2005/own.pdf": PDF + b"0"})
    ev = _evidence(tmp_path, cfg)
    _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: PDF}), evidence=ev)
    plan2 = tmp_path / "p2.csv"
    plan2.write_text("doc_id,action,candidates,note\nd1,retire,duplicate-of:own,later\n")
    s = ra.replace_artifacts(cfg, plan2, write=True, csv_path=cfg.reports_dir / "r2.csv", now=NOW)
    assert _one(s)["outcome"] == "retired"
    assert (cfg.data_dir / "raw_orphans/us/D1/2005/d1.html").exists()
    assert (cfg.data_dir / "raw_orphans/us/D1/2005/d1.pdf").exists()


def test_report_has_artifact_origin(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: PDF}),
         evidence=_evidence(tmp_path, cfg))
    line = next(csv.DictReader(open(cfg.reports_dir / "r.csv")))
    assert line["artifact_origin"] == "paper" and line["action"] == "paper"


# -- render ------------------------------------------------------------------------

def _fake_renderer(pages_by_url):
    calls = []

    def render(url, out):
        calls.append(url)
        out.write_bytes(make_pdf([[pages_by_url[url]]]))
    render.calls = calls
    return render


def test_render_page_row_shape(tmp_path):
    cfg = _setup(tmp_path, [_row(document_url="https://www.boj.or.jp/x.htm")])
    r = _fake_renderer({"https://www.boj.or.jp/x.htm": "boj page"})
    f = Fetch()
    plan = _plan(tmp_path, [["d1", "render-page", "https://www.boj.or.jp/x.htm", "TASK-175"]])
    s = _run(cfg, plan, write=True, fetch=f, renderer=r)
    assert _one(s)["outcome"] == "rendered"
    row = _rows(cfg)["d1"]
    assert row["local_path"] == "raw/us/D1/2005/d1.pdf" and row["mime_type"] == "application/pdf"
    assert row["html_path"] == "raw/us/D1/2005/d1.html" and row["sha256"] == sha(HTML)
    assert row["artifact_origin"] == "rendered-page" and "artifact_captured_at" not in row
    assert "abstract_path" not in row
    assert row["local_sha256"] == sha((cfg.data_dir / row["local_path"]).read_bytes())
    assert f.renders == ["https://www.boj.or.jp/x.htm"]
    assert not is_stampable_owner(row, cfg)


def test_rendering_that_cannot_be_read_back_has_no_hash(tmp_path, monkeypatch):
    cfg = _setup(tmp_path, [_row(extra={"local_sha256": "ab" * 32})])
    real = ra._disk
    monkeypatch.setattr(ra, "_disk", lambda p: (None, "") if p.name == "d1.pdf" else real(p))
    plan = _plan(tmp_path, [["d1", "render-page", "https://r.example/p", "x"]])
    s = _run(cfg, plan, write=True, renderer=_fake_renderer({"https://r.example/p": "page"}))
    assert _one(s)["outcome"] == "rendered"
    assert "local_sha256" not in _rows(cfg)["d1"]


def test_render_sections_joined_in_order(tmp_path):
    from pypdf import PdfReader
    urls = ["https://r.example/p/", "https://r.example/p/a.html", "https://r.example/p/b.html"]
    cfg = _setup(tmp_path, [_row()])
    r = _fake_renderer({u: f"section {i}" for i, u in enumerate(urls)})
    plan = _plan(tmp_path, [["d1", "render-sections", " ".join(urls), "TASK-175"]])
    s = _run(cfg, plan, write=True, renderer=r)
    assert _one(s)["outcome"] == "rendered"
    reader = PdfReader(io.BytesIO((cfg.data_dir / "raw/us/D1/2005/d1.pdf").read_bytes()))
    assert [p.extract_text().strip() for p in reader.pages] == ["section 0", "section 1",
                                                                "section 2"]
    row = _rows(cfg)["d1"]
    assert row["artifact_origin"] == "rendered-sections" and row["sha256"] == sha(HTML)
    assert row["local_sha256"] == sha((cfg.data_dir / row["local_path"]).read_bytes())


def test_render_failure_writes_nothing(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    before = _tree(cfg.data_dir)

    def boom(url, out):
        raise RuntimeError("chrome died")
    plan = _plan(tmp_path, [["d1", "render-page", "https://r.example/p", "x"]])
    s = _run(cfg, plan, write=True, renderer=boom)
    assert _one(s)["outcome"] == "error"
    assert {k: v for k, v in _tree(cfg.data_dir).items() if not k.startswith("reports/")} == \
        {k: v for k, v in before.items() if not k.startswith("reports/")}


def test_killed_render_orphan_pdf_overwritten(tmp_path):
    cfg = _setup(tmp_path, [_row()], files={"raw/us/D1/2005/d1.pdf": b"%PDF-half"})
    r = _fake_renderer({"https://r.example/p": "page"})
    plan = _plan(tmp_path, [["d1", "render-page", "https://r.example/p", "x"]])
    s = _run(cfg, plan, write=True, renderer=r)
    assert _one(s)["outcome"] == "rendered"
    assert (cfg.data_dir / "raw/us/D1/2005/d1.pdf").read_bytes() != b"%PDF-half"


def test_render_dry_run_no_chrome(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    r = _fake_renderer({})
    plan = _plan(tmp_path, [["d1", "render-page", "https://r.example/p", "x"]])
    s = _run(cfg, plan, write=False, renderer=r)
    assert _one(s)["outcome"] == "would-render" and r.calls == []


def test_render_rerun_is_already_fixed(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    r = _fake_renderer({"https://r.example/p": "page"})
    plan = _plan(tmp_path, [["d1", "render-page", "https://r.example/p", "x"]])
    _run(cfg, plan, write=True, renderer=r)
    s = _run(cfg, plan, write=True, renderer=r)
    assert _one(s)["outcome"] == "already-fixed" and len(r.calls) == 1


def test_cli_paper_needs_evidence_and_passes_options(tmp_path, monkeypatch):
    from cb_corpus import cli
    cfg = _setup(tmp_path, [_row()])
    plan = _plan(tmp_path, [PAPER_LINE])
    assert cli.main(["replace-artifact", "--plan", str(plan)]) == 1          # no --evidence
    seen = {}

    def fake(cfg_, plan_, **kw):
        seen.update(kw)
        return ra.ReplaceSummary(dry_run=True, plan=str(plan_), csv_path="x",
                                 counts={"changed-since-plan": 1})
    monkeypatch.setattr(ra, "replace_artifacts", fake)
    rc = cli.main(["replace-artifact", "--plan", str(plan), "--evidence", "e.jsonl",
                   "--cache-dir", "c", "--min-delay", "3"])
    assert rc == 3
    assert seen["evidence_path"] == "e.jsonl" and seen["cache_dir"] == "c"
    assert seen["polite"].min_delay == 3.0



def test_two_paper_lines_same_sha_dry_run_agrees_with_write(tmp_path):
    cfg = _setup(tmp_path, [_row(), _row("t2")])
    ev = _evidence(tmp_path, cfg)
    _evidence(tmp_path, cfg, "t2")
    plan = _plan(tmp_path, [PAPER_LINE, ["t2", "paper", f"{RAW} sha256:{sha(PDF)}", "x"]])
    dry = _run(cfg, plan, write=False, fetch=Fetch({RAW: PDF}), evidence=ev)
    wet = _run(cfg, plan, write=True, fetch=Fetch({RAW: PDF}), evidence=ev)
    assert _one(dry, "t2")["outcome"] == _one(wet, "t2")["outcome"] == "duplicate-of:d1"


def test_row_changed_under_lock_removes_the_new_file(tmp_path, monkeypatch):
    cfg = _setup(tmp_path, [_row()])
    real = ra.merge_rows_locked

    def sneaky(cfg_, merges):
        for bank, fns in merges.items():
            for doc_id in list(fns):
                inner = fns[doc_id]
                fns[doc_id] = lambda r, inner=inner: inner({**r, "sha256": "f" * 64})
        return real(cfg_, merges)
    monkeypatch.setattr(ra, "merge_rows_locked", sneaky)
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: PDF}),
             evidence=_evidence(tmp_path, cfg))
    assert _one(s)["outcome"] == "row-changed-since-plan"
    assert not (cfg.data_dir / "raw/us/D1/2005/d1.pdf").exists()


def test_evidence_without_row_keys_is_mismatch(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    p = tmp_path / "ev.jsonl"
    p.write_text(json.dumps({"doc_id": "d1", "sha256": sha(PDF), "winning_url": RAW}) + "\n")
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: PDF}), evidence=p)
    assert _one(s)["outcome"] == "error" and "evidence-mismatch" in _one(s)["error"]


def test_render_plan_with_stale_evidence(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    ev = _evidence(tmp_path, cfg, row_sha256="0" * 64)
    plan = _plan(tmp_path, [["d1", "render-page", "https://r.example/p", "x"]])
    s = _run(cfg, plan, write=True, evidence=ev, renderer=_fake_renderer({"https://r.example/p": "p"}))
    assert _one(s)["outcome"] == "row-changed-since-plan"


def test_section_failing_midway_leaves_nothing(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    urls = ["https://r.example/p/", "https://r.example/p/a.html"]

    def render(url, out):
        if url.endswith("a.html"):
            raise RuntimeError("timeout")
        out.write_bytes(make_pdf([["first"]]))
    plan = _plan(tmp_path, [["d1", "render-sections", " ".join(urls), "x"]])
    s = _run(cfg, plan, write=True, renderer=render)
    assert _one(s)["outcome"] == "error"
    folder = cfg.data_dir / "raw/us/D1/2005"
    assert sorted(p.name for p in folder.iterdir()) == ["d1-old.html", "d1.html"]


def test_undersized_section_refused(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    urls = ["https://r.example/p/", "https://r.example/p/a.html"]

    def render(url, out):
        out.write_bytes(make_pdf([["x"]], pad=1) if url.endswith("a.html") else make_pdf([["y"]]))
    plan = _plan(tmp_path, [["d1", "render-sections", " ".join(urls), "x"]])
    s = _run(cfg, plan, write=True, renderer=render)
    assert _one(s)["outcome"] == "error" and "rendered badly" in _one(s)["error"]


def test_orphan_destination_with_other_bytes(tmp_path):
    cfg = _setup(tmp_path, [_row()], files={"raw_orphans/us/D1/2005/d1-old.html": b"other"})
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: PDF}),
             evidence=_evidence(tmp_path, cfg))
    assert _one(s)["outcome"] == "orphan-move-failed"
    assert _rows(cfg)["d1"]["mime_type"] == "application/pdf"          # swap kept


def test_stale_path_aliasing_the_old_local_path_is_not_moved(tmp_path):
    row = _row(extra={"html_path": "raw/us/D1//2005/d1.html"})
    cfg = _setup(tmp_path, [row])
    (cfg.data_dir / "raw/us/D1/2005/d1.html").write_bytes(HTML)     # the alias wrote over it
    s = _run(cfg, _plan(tmp_path, [PAPER_LINE]), write=True, fetch=Fetch({RAW: PDF}),
             evidence=_evidence(tmp_path, cfg))
    assert _one(s)["outcome"] == "swapped"
    assert (cfg.data_dir / "raw/us/D1/2005/d1.html").exists()


def test_rerun_after_a_later_replace_entry_is_already_fixed(tmp_path):
    cfg = _setup(tmp_path, [_row()])
    ev, plan = _evidence(tmp_path, cfg), _plan(tmp_path, [PAPER_LINE])
    _run(cfg, plan, write=True, fetch=Fetch({RAW: PDF}), evidence=ev)
    lines = cfg.manifest_file("us").read_text().splitlines()
    r = json.loads(lines[0])
    r["artifact_replaced"].append({"at": "later", "from_url": "x", "previous_sha256": "y"})
    cfg.manifest_file("us").write_text(json.dumps(r) + "\n")
    s = _run(cfg, plan, write=True, fetch=Fetch(), evidence=ev)
    assert _one(s)["outcome"] == "already-fixed"


def test_cli_plain_replace_plan_with_broken_rules_still_runs(tmp_path, monkeypatch):
    from cb_corpus import cli
    monkeypatch.setattr("cb_corpus.abstract_rules.RULES_PATH", tmp_path / "missing.toml")
    plan = tmp_path / "p.csv"
    plan.write_text("doc_id,action,candidates,note\nzz,retire,duplicate-of:yy,x\n")
    seen = {}

    def fake(cfg_, plan_, **kw):
        seen.update(kw)
        return ra.ReplaceSummary(dry_run=True, plan=str(plan_), csv_path="x", counts={})
    monkeypatch.setattr(ra, "replace_artifacts", fake)
    assert cli.main(["replace-artifact", "--plan", str(plan)]) == 0 and seen["polite"] is None


def test_two_rows_sharing_one_stale_html_path(tmp_path):
    a = _row()
    b = _row("t2", extra={"html_path": "raw/us/D1/2005/d1-old.html"})
    cfg = _setup(tmp_path, [a, b])
    ev = _evidence(tmp_path, cfg)
    pdf2 = make_pdf([["2005-34", "another paper"]])
    raw2 = RAW.replace("200533", "200534")
    _evidence(tmp_path, cfg, "t2", sha256=sha(pdf2), winning_url=raw2)
    plan = _plan(tmp_path, [PAPER_LINE, ["t2", "paper", f"{raw2} sha256:{sha(pdf2)}", "x"]])
    s = _run(cfg, plan, write=True, fetch=Fetch({RAW: PDF, raw2: pdf2}), evidence=ev)
    assert _one(s, "d1")["outcome"] == "swapped" and _one(s, "t2")["outcome"] == "swapped"
    assert (cfg.data_dir / "raw_orphans/us/D1/2005/d1-old.html").exists()   # moved by the last
