"""TASK-86 (deep review 12-03, Important): a torn append must not weld the next
row onto its fragment; appends and rewrites reach the disk (fsync) before
they count; a second torn fragment never overwrites the first; the dedup
index never claims a row the manifest does not hold."""
from __future__ import annotations

import json
import os
from datetime import date

import pytest

from cb_corpus import storage as storage_mod
from cb_corpus.config import Config
from cb_corpus.models import DocRecord
from cb_corpus.storage import Storage, apply_row_updates, iter_manifest_rows, merge_rows_locked
from cb_corpus.taxonomy import DocType
from tests.conftest import pdf_body


def _rec(i: int) -> DocRecord:
    return DocRecord(bank_code="aa", doc_type=DocType.D1, title=f"paper {i}",
                     document_url=f"https://ex.test/p{i}.pdf", date=date(2026, 12, 1),
                     mime_type="application/pdf")


def _storage(tmp_path) -> Storage:
    st = Storage(Config(data_dir=tmp_path))
    st.fetcher.get_bytes = lambda url: (pdf_body(f"%PDF-1.4 {url}".encode()), "application/pdf")
    return st


def _manifest(tmp_path):
    return tmp_path / "manifest" / "aa.jsonl"


def test_an_append_after_a_torn_tail_does_not_weld(tmp_path):
    st = _storage(tmp_path)
    assert st.save(_rec(1)) == "saved"
    path = _manifest(tmp_path)
    with path.open("ab") as fh:                       # ENOSPC mid-append
        fh.write(b'{"doc_id": "torn", "tit')
    assert st.save(_rec(2)) == "saved"                # same process, no re-read
    assert st.save(_rec(3)) == "saved"
    rows = list(iter_manifest_rows(Config(data_dir=tmp_path), "aa"))   # no hard stop
    assert [r["title"] for r in rows] == ["paper 1", "paper 2", "paper 3"]
    assert path.read_bytes().endswith(b"\n")
    (torn,) = list(path.parent.glob("aa.jsonl.torn*"))
    assert torn.read_bytes() == b'{"doc_id": "torn", "tit'


def test_a_complete_last_row_without_its_newline_is_kept(tmp_path):
    st = _storage(tmp_path)
    assert st.save(_rec(1)) == "saved"
    path = _manifest(tmp_path)
    path.write_bytes(path.read_bytes().rstrip(b"\n"))   # a tool wrote it without "\n"
    assert st.save(_rec(2)) == "saved"
    rows = list(iter_manifest_rows(Config(data_dir=tmp_path), "aa"))
    assert [r["title"] for r in rows] == ["paper 1", "paper 2"]
    assert not list(path.parent.glob("aa.jsonl.torn*"))


def test_a_second_torn_fragment_does_not_overwrite_the_first(tmp_path):
    st = _storage(tmp_path)
    path = _manifest(tmp_path)
    for i, frag in ((1, b'{"doc_id": "first'), (2, b'{"doc_id": "second')):
        assert st.save(_rec(i)) == "saved"
        with path.open("ab") as fh:
            fh.write(frag)
        st.save(_rec(10 + i))
    kept = sorted(p.read_bytes() for p in path.parent.glob("aa.jsonl.torn*"))
    assert kept == [b'{"doc_id": "first', b'{"doc_id": "second']


def test_the_same_fragment_seen_twice_is_kept_once(tmp_path):
    path = _manifest(tmp_path)
    path.parent.mkdir(parents=True)
    storage_mod._save_torn(path, b"frag")
    storage_mod._save_torn(path, b"frag")
    assert len(list(path.parent.glob("aa.jsonl.torn*"))) == 1


def _fsync_calls(monkeypatch):
    calls = []
    real = os.fsync

    def spy(fd):
        calls.append(fd)
        return real(fd)
    monkeypatch.setattr(storage_mod.os, "fsync", spy)
    return calls


def test_an_append_is_fsynced_on_the_manifest_itself(tmp_path, monkeypatch):
    st = _storage(tmp_path)
    st._append(_rec(1))                              # the file exists now
    synced = []
    real = os.fsync

    def spy(fd):
        synced.append(os.fstat(fd).st_ino)
        return real(fd)
    monkeypatch.setattr(storage_mod.os, "fsync", spy)
    st._append(_rec(2))
    assert _manifest(tmp_path).stat().st_ino in synced


def test_a_whitespace_tail_is_not_a_fragment(tmp_path):
    st = _storage(tmp_path)
    assert st.save(_rec(1)) == "saved"
    path = _manifest(tmp_path)
    with path.open("ab") as fh:
        fh.write(b"   ")
    assert st.save(_rec(2)) == "saved"
    assert not list(path.parent.glob("aa.jsonl.torn*"))
    assert [r["title"] for r in iter_manifest_rows(st.cfg, "aa")] == ["paper 1", "paper 2"]


def test_the_fragment_is_on_disk_before_the_cut(tmp_path, monkeypatch):
    st = _storage(tmp_path)
    assert st.save(_rec(1)) == "saved"
    path = _manifest(tmp_path)
    with path.open("ab") as fh:
        fh.write(b'{"doc_id": "torn')
    order = []
    real_fsync = os.fsync
    monkeypatch.setattr(storage_mod.os, "fsync",
                        lambda fd: (order.append(os.fstat(fd).st_ino), real_fsync(fd))[1])
    st._append(_rec(2))
    (torn,) = list(path.parent.glob("aa.jsonl.torn*"))
    assert order[0] == torn.stat().st_ino            # the fragment first, then the manifest


@pytest.mark.parametrize("rewrite", ["apply_row_updates", "merge_rows_locked",
                                     "remove_rows_locked", "write_per_bank_unlocked"])
def test_rewrites_fsync_before_the_replace(tmp_path, monkeypatch, rewrite):
    st = _storage(tmp_path)
    rec = _rec(1)
    st.save(rec)
    (row,) = list(iter_manifest_rows(st.cfg, "aa"))
    order = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(storage_mod.os, "fsync", lambda fd: (order.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(storage_mod.os, "replace",
                        lambda a, b: (order.append("replace"), real_replace(a, b))[1])
    if rewrite == "apply_row_updates":
        apply_row_updates(st.cfg, {row["doc_id"]: dict(row, title="new")})
    elif rewrite == "merge_rows_locked":
        def merge(r):
            r["title"] = "new"
            return True
        merge_rows_locked(st.cfg, {"aa": {row["doc_id"]: merge}})
    elif rewrite == "remove_rows_locked":
        st.save(_rec(2))
        order.clear()
        storage_mod.remove_rows_locked(st.cfg, {"aa": {row["doc_id"]}})
    else:
        storage_mod._write_per_bank_unlocked(st.cfg, [dict(row, title="new")])
    assert "replace" in order and "fsync" in order[:order.index("replace")]
    if rewrite != "remove_rows_locked":
        (row,) = list(iter_manifest_rows(st.cfg, "aa"))
        assert row["title"] == "new"


def test_a_failed_append_leaves_no_row_in_the_dedup_index(tmp_path, monkeypatch):
    st = _storage(tmp_path)
    rec = _rec(1)

    def full_disk(r):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(st, "_append", full_disk)
    with pytest.raises(OSError):
        st.save(rec)
    assert rec.doc_id not in st._ids
    monkeypatch.undo()
    assert st.save(_rec(1)) == "saved"               # a retry in the same run saves it


def test_reindex_indexes_only_after_the_append(tmp_path, monkeypatch):
    st = _storage(tmp_path)
    f = tmp_path / "raw" / "aa" / "D1" / "2026" / "x.pdf"
    f.parent.mkdir(parents=True)
    f.write_bytes(pdf_body(b"%PDF-1.4 on disk"))
    rec = _rec(1)

    def full_disk(r):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(st, "_append", full_disk)
    with pytest.raises(OSError):
        st.reindex(rec, f)
    assert rec.doc_id not in st._ids
