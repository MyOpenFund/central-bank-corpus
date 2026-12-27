"""The command `central-bank-corpus` (cb_corpus/library/cli.py)."""
import csv
import io
import json
from datetime import datetime, timedelta, timezone

import pytest

from cb_corpus.library import cli, listfile
from cb_corpus.library.fetch import Result
from cb_corpus.library.listfile import ListError
from tests.test_library_list import row, write

ROWS = [
    row(doc_id="1" * 16, date="2024-03-07", title="March \x1b[31mred\nline"),
    row(doc_id="2" * 16, date="2023-01-05", title="金融政策"),
    row(doc_id="3" * 16, source_code="us", doc_type="D1", date="2015-01-01", date_precision=None,
        document_url="https://www.federalreserve.gov/x.htm", mime_type="text/html"),
    row(doc_id="4" * 16, date=None, date_precision=None),
]


@pytest.fixture(autouse=True)
def a_list(tmp_path, monkeypatch):
    monkeypatch.setattr(listfile, "SHIPPED", tmp_path / "shipped.gz")
    monkeypatch.setenv("CB_CORPUS_HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    write(tmp_path, ROWS, "shipped.gz", when=datetime.now(timezone.utc) - timedelta(days=14, hours=1))


@pytest.fixture
def run(capsys):
    def go(*args):
        code = cli.main(list(args))
        out = capsys.readouterr()
        return code, out.out, out.err
    return go


def test_list_table(run):
    code, out, err = run("list", "--bank", "ecb")
    assert code == 0 and "\x1b" not in out
    lines = out.splitlines()
    assert len(lines) == 3 and "2023-01-05" in lines[0] and "金融政策" in lines[0]
    assert "undated" in lines[2]
    assert "3 documents" in err and "14 days old" in err and "update" in err and "ccccccc" in err


def test_list_says_when_a_date_is_a_guess(run):
    _, out, _ = run("list", "--bank", "us")
    assert "2015?" in out and "2015-01-01" not in out


def test_list_csv_and_jsonl(run):
    _, out, _ = run("list", "--format", "csv")
    got = list(csv.DictReader(io.StringIO(out)))
    assert len(got) == 4 and got[-1]["date_precision"] == "unstated"
    assert got[1]["title"] == "March \x1b[31mred\nline"
    _, out, _ = run("list", "--format", "jsonl", "--limit", "2")
    rows = [json.loads(ln) for ln in out.splitlines()]
    assert [r["date"] for r in rows] == ["2023-01-05", "2024-03-07"]


def test_period_counts_the_undated(run):
    code, out, err = run("list", "--bank", "ecb", "--since", "2024")
    assert code == 0 and len(out.splitlines()) == 1 and "1 undated" in err


def test_several_banks_and_types(run):
    assert len(run("list", "--bank", "ecb,us")[1].splitlines()) == 4
    assert len(run("list", "--bank", "ecb", "--bank", "US", "--type", "d1")[1].splitlines()) == 1


@pytest.mark.parametrize("args", [
    ["list", "--bank", "zz"], ["list", "--type", "Z1"], ["list", "--since", "yesterday"],
    ["list", "--since", "2024", "--until", "2023"], ["list", "--limit", "0"], ["list", "--bank", ","],
    ["download"], ["download", "--limit", "3"], ["download", "--bank", "ecb", "--delay", "0.1"],
    ["download", "--bank", "ecb", "--delay", "nan"], ["nope"], []])
def test_wrong_usage(run, args, capsys):
    try:
        code = cli.main(args)
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr()
    assert code == 2 and out.out == "" and out.err


def test_nothing_found(run):
    code, out, err = run("list", "--bank", "jp")
    assert (code, out) == (0, "") and "0 documents" in err


def test_banks_and_types(run):
    code, out, err = run("banks")
    ecb = next(ln for ln in out.splitlines() if ln.startswith("ecb"))
    assert code == 0 and "European Central Bank" in ecb and "3" in ecb.split()
    assert len(out.splitlines()) == 2
    code, out, _ = run("types")
    assert code == 0 and "Working paper" in out


def test_info(run):
    code, out, _ = run("info")
    assert code == 0
    for part in ("0.1.0", "c" * 40, "shipped", "4 documents", "non-commercial", "CC BY 4.0"):
        assert part in out


def test_no_list(run, tmp_path):
    (tmp_path / "shipped.gz").unlink()
    code, out, err = run("list")
    assert (code, out) == (1, "") and "central-bank-corpus update" in err


# -- download --------------------------------------------------------------

@pytest.fixture
def downloads(monkeypatch):
    seen = {}

    def fake(docs, to, client=None, on_result=None):
        seen.update(docs=docs, to=str(to), politeness=client.politeness)
        client.stopped.update(seen.get("stop", {}))
        res = [Result(d, s, "https://x: HTTP 403") for d, s in zip(docs, seen["status"])]
        for r in res:
            on_result(r)
        return res
    monkeypatch.setattr(cli, "download", fake)
    seen["status"] = ["saved"] * 9
    return seen


def test_download(run, downloads):
    code, out, err = run("download", "--bank", "ecb", "--since", "2023", "--delay", "3")
    assert code == 0 and [d.doc_id[0] for d in downloads["docs"]] == ["2", "1"]
    assert downloads["to"] == "central-bank-documents" and downloads["politeness"].delay_seconds == 3
    for part in ("2 documents", "belong to the institutions", "non-commercial", "days old", "2 saved"):
        assert part in err


@pytest.mark.parametrize("bad", ["failed", "gone", "not-tried"])
def test_an_incomplete_download_ends_with_3(run, downloads, bad):
    downloads["status"] = ["saved", bad]
    downloads["stop"] = {"www.ecb.europa.eu": "5 failures in a row, the last one: HTTP 403"}
    code, _, err = run("download", "--bank", "ecb", "--since", "2023", "--to", "d")
    assert code == 3 and "HTTP 403" in err and f"1 {bad}" in err and "\x1b" not in err
    assert "www.ecb.europa.eu left alone" in err


def test_abstract_pages_are_said(run, downloads):
    _, _, err = run("download", "--bank", "us")
    assert "1 working paper" in err and "abstract" in err


def test_all(run, downloads):
    assert run("download", "--all")[0] == 0 and len(downloads["docs"]) == 4


def test_dry_run_asks_and_writes_nothing(run, tmp_path):
    before = sorted(tmp_path.iterdir())
    code, out, err = run("download", "--bank", "ecb", "--dry-run")     # sockets are disabled
    assert code == 0 and "nothing downloaded" in err and out == ""
    assert sorted(tmp_path.iterdir()) == before


def test_errors_of_the_run(run, downloads, monkeypatch):
    def boom(exc):
        def f(*a, **k):
            raise exc
        return f
    for exc, code, says in ((OSError(28, "No space left"), 1, "No space"),
                            (ValueError("inside the installed package"), 2, "inside"),
                            (KeyboardInterrupt(), 130, "same command")):
        monkeypatch.setattr(cli, "download", boom(exc))
        got, _, err = run("download", "--bank", "ecb")
        assert got == code and says in err


def test_update(run, monkeypatch):
    monkeypatch.setattr(cli, "update", lambda: listfile.load_list())
    code, _, err = run("update")
    assert code == 0 and "4 documents" in err

    def fails():
        raise ListError("update failed: down")
    monkeypatch.setattr(cli, "update", fails)
    assert run("update")[0] == 1


def test_a_closed_pipe_ends_quietly(monkeypatch, capsys):
    class Closed(io.StringIO):
        def write(self, s):
            raise BrokenPipeError

        def fileno(self):
            raise io.UnsupportedOperation
    monkeypatch.setattr("sys.stdout", Closed())
    assert cli.main(["list"]) == 0
    assert "Traceback" not in capsys.readouterr().err
