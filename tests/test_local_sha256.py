"""`local-sha256`: the stored file's own hash, on the rows made by a conversion."""
from __future__ import annotations

import csv
import hashlib
import json

import pytest

from cb_corpus import cli, local_sha256 as lsh
from cb_corpus.config import Config
from tests.conftest import pdf_body

PDF = pdf_body(b"%PDF-1.4 printed page")
PAPER = pdf_body(b"%PDF-1.4 a real paper")
HTML = b"<html>the page</html>"


def sha(b):
    return hashlib.sha256(b).hexdigest()


def _row(doc_id, bank="us", **over):
    base = f"raw/{bank}/A3/2024/{doc_id}"
    row = {"corpus": "central-bank", "source_code": bank, "doc_type": "A3", "title": doc_id,
           "document_url": f"https://e.test/{doc_id}.html", "date": "2024-01-01",
           "mime_type": "application/pdf", "sha256": sha(HTML), "local_path": base + ".pdf",
           "html_path": base + ".html", "doc_id": doc_id}
    row.update(over)
    return row


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = Config(data_dir=tmp_path / "data")
    c.manifest_dir.mkdir(parents=True)
    monkeypatch.setattr(cli, "Config", lambda: c)
    return c


def _store(cfg, *pairs):
    """(row, bytes of its file or None) in the manifests and on disk."""
    by_bank = {}
    for row, body in pairs:
        by_bank.setdefault(row["source_code"], []).append(row)
        if body is not None:
            p = cfg.data_dir / row["local_path"]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(body)
    for bank, rows in by_bank.items():
        cfg.manifest_file(bank).write_text("".join(json.dumps(r) + "\n" for r in rows))


def _read(cfg, bank="us"):
    return {r["doc_id"]: r for r in
            map(json.loads, cfg.manifest_file(bank).read_text().splitlines())}


def _run(capsys, *args):
    capsys.readouterr()
    rc = cli.main(["local-sha256", *args])
    out = json.loads(capsys.readouterr().out)
    with open(out["csv_path"], newline="") as fh:
        return rc, out, {x["doc_id"]: x for x in csv.DictReader(fh)}


FETCHED = _row("fetched", html_path=None, sha256=sha(PAPER))
#: an abstract page: `html_path` is an older copy of the page, the file is HTML.
ABSTRACT = _row("abstract", mime_type="text/html", local_path="raw/us/A3/2024/abstract.html",
                html_path="raw/us/A3/2024/older.html")


def test_dry_run_reports_and_leaves_the_manifests(cfg, capsys):
    _store(cfg, (_row("a"), PDF), (_row("b", "ecb"), PDF), (FETCHED, PAPER), (ABSTRACT, HTML))
    before = cfg.manifest_file("us").read_bytes()
    rc, out, lines = _run(capsys)
    assert rc == 0 and out["dry_run"]
    assert out["counts"] == {"would-fill": 2}
    assert out["by_bank"] == {"ecb": {"would-fill": 1}, "us": {"would-fill": 1}}
    assert set(lines) == {"a", "b"} and lines["a"]["file_sha256"] == sha(PDF)
    assert cfg.manifest_file("us").read_bytes() == before


def test_write_adds_the_key_only_and_is_idempotent(cfg, capsys):
    _store(cfg, (_row("a"), PDF), (FETCHED, PAPER), (ABSTRACT, HTML))
    rc, out, _ = _run(capsys, "--write")
    assert rc == 0 and out["counts"] == {"filled": 1}
    assert _read(cfg) == {"a": {**_row("a"), "local_sha256": sha(PDF)}, "fetched": FETCHED,
                          "abstract": ABSTRACT}
    after = cfg.manifest_file("us").read_bytes()
    rc, out, _ = _run(capsys, "--write")
    assert rc == 0 and out["counts"] == {"already-set": 1}
    assert cfg.manifest_file("us").read_bytes() == after


def test_one_bank_only(cfg, capsys):
    _store(cfg, (_row("a"), PDF), (_row("b", "ecb"), PDF))
    rc, out, _ = _run(capsys, "--write", "--banks", "ecb")
    assert out["by_bank"] == {"ecb": {"filled": 1}}
    assert "local_sha256" not in _read(cfg)["a"] and "local_sha256" in _read(cfg, "ecb")["b"]


def test_no_hash_for_a_file_that_proves_nothing(cfg, capsys):
    _store(cfg, (_row("gone"), None), (_row("empty"), b""), (_row("cut"), PDF[:-20]),
           (_row("folder"), None), (_row("ok"), PDF))
    (cfg.data_dir / "raw/us/A3/2024/folder.pdf").mkdir()          # OSError on read
    rc, out, lines = _run(capsys, "--write")
    assert rc == 3
    assert {d: x["outcome"] for d, x in lines.items()} == {
        "gone": "missing", "empty": "empty", "cut": "bad-pdf", "folder": "unreadable",
        "ok": "filled"}
    assert [d for d, r in _read(cfg).items() if "local_sha256" in r] == ["ok"]


def test_a_stored_hash_that_differs_is_reported_not_overwritten(cfg, capsys):
    stale = _row("a", local_sha256="ab" * 32)
    # a stale key on a row that is no conversion is seen too
    left = _row("b", html_path=None, sha256=sha(PAPER), local_sha256="cd" * 32)
    _store(cfg, (stale, PDF), (left, PAPER))
    rc, out, lines = _run(capsys, "--write")
    assert rc == 3 and out["counts"] == {"differs": 2}
    assert lines["a"]["stored_local_sha256"] == "ab" * 32
    assert lines["a"]["file_sha256"] == sha(PDF)
    assert _read(cfg) == {"a": stale, "b": left}


def test_a_replaced_artifact_needs_none_and_a_damaged_one_gets_none(cfg, capsys):
    """`replace-artifact replace` keeps html_path and sets sha256 to the file's."""
    replaced = {"artifact_replaced": [{"at": "x", "action": "render-page"},
                                      {"at": "y", "from_url": "u"}], "sha256": sha(PAPER)}
    legacy = {"artifact_replaced": {"at": "y", "from_url": "u"}, "sha256": sha(PAPER)}
    rendered = {"artifact_replaced": [{"at": "x", "action": "render-page"}]}
    _store(cfg, (_row("good", **replaced), PAPER), (_row("bad", **replaced), PDF),
           (_row("old", **legacy), PDF), (_row("rend", **rendered), PDF))
    rc, _, lines = _run(capsys, "--write")
    assert rc == 3
    assert {d: x["outcome"] for d, x in lines.items()} == {
        "good": "as-fetched", "bad": "damaged", "old": "damaged", "rend": "filled"}
    assert [d for d, r in _read(cfg).items() if "local_sha256" in r] == ["rend"]


@pytest.mark.parametrize("change", [{"sha256": "ef" * 32}, {"local_sha256": "ef" * 32},
                                    {"html_path": None}])
def test_a_row_changed_during_the_run_is_left_alone(cfg, capsys, monkeypatch, change):
    _store(cfg, (_row("a"), PDF))
    real = lsh.merge_rows_locked

    def other_writer_first(c, merges):
        _store(cfg, (_row("a", **change), None))
        return real(c, merges)
    monkeypatch.setattr(lsh, "merge_rows_locked", other_writer_first)
    rc, out, _ = _run(capsys, "--write")
    assert rc == 3 and out["counts"] == {"row-changed": 1}
    assert _read(cfg)["a"] == _row("a", **change)
