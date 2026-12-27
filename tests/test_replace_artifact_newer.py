"""replace-artifact `paper`: a paper that may be newer than its row's date is
not written without an explicit yes (`--allow-newer`)."""
from __future__ import annotations

import csv
import json

import pytest

from cb_corpus import cli, replace_artifact as ra
from tests.test_replace_artifact_swap import (PDF, Fetch, _evidence, _one, _plan, _row, _rows,
                                              _run, _setup, _tree, sha)

BDF = "https://www.banque-france.fr"
WP933 = f"{BDF}/system/files/2025-05/WP933_0.pdf"
ABS933 = f"{BDF}/en/publications-and-statistics/publications/wp-933"


def _wb(url, ts="20050801000000"):
    return f"https://web.archive.org/web/{ts}id_/{url}"


def _go(tmp_path, url, *, write=True, allow=(), row=None, original=None, drop=(), **ev):
    """One `paper` line choosing `url`; returns (cfg, summary, fetch)."""
    row = {"date": "2005-07-01", "date_precision": "month", **(row or {})}
    cfg = _setup(tmp_path, [_row(bank="fr", document_url=ABS933, extra=row)])
    ev = {"winning_url": url, "original_url": original or url.split("id_/")[-1],
          "reference_date": row["date"], **ev}
    path = _evidence(tmp_path, cfg, **ev)
    if drop:
        rec = json.loads(path.read_text())
        path.write_text(json.dumps({k: v for k, v in rec.items() if k not in drop}) + "\n")
    fetch = Fetch({url: PDF})
    plan = _plan(tmp_path, [["d1", "paper", f"{url} sha256:{sha(PDF)}", "n"]])
    s = ra.replace_artifacts(cfg, plan, write=write, csv_path=cfg.reports_dir / "r.csv",
                             evidence_path=path, polite=fetch, allow_newer=allow)
    return cfg, s, fetch


@pytest.mark.parametrize("write", [False, True])
def test_wp933_is_refused_by_default(tmp_path, write):
    """Row dated 2023-12-19, the site's file re-uploaded in May 2025."""
    row = {"date": "2023-12-19", "date_precision": "day", "date_source": "bank_site",
           "year": 2023}
    cfg, s, fetch = _go(tmp_path, WP933, write=write, row=row, revision_possible=True,
                        captured_at="2026-12-28T00:00:00Z")
    r = _one(s)
    assert r["outcome"] == "needs-approval:re-upload+live-file"
    assert "uploaded 2025-05" in r["newer_detail"] and "WP933_0.pdf" in r["newer_detail"]
    assert fetch.calls == []
    kept = _rows(cfg)["d1"]
    assert kept["mime_type"] == "text/html" and "artifact_replaced" not in kept
    assert not any(p.endswith(".pdf") for p in _tree(cfg.data_dir))
    assert s.counts == {"needs-approval": 1}
    assert s.needs_approval == {"fr": {"lines": 1, "re-upload": 1, "live-file": 1}}
    with open(s.csv_path, newline="") as fh:
        line = next(csv.DictReader(fh))
    assert line["outcome"] == r["outcome"] and line["newer_reasons"] == "re-upload+live-file"


def test_every_reason_must_be_allowed(tmp_path):
    row = {"date": "2023-12-19", "date_precision": "day"}
    for i, (allow, outcome) in enumerate([
            (["live-file"], "needs-approval:re-upload"),
            (["re-upload"], "needs-approval:live-file"),
            (["captured-late", "evidence-missing"], "needs-approval:re-upload+live-file"),
            (["re-upload", "live-file"], "swapped")]):
        tmp = tmp_path / str(i)
        tmp.mkdir()
        cfg, s, _ = _go(tmp, WP933, row=row, allow=allow, revision_possible=True)
        assert _one(s)["outcome"] == outcome
    done = _rows(cfg)["d1"]
    assert done["artifact_replaced"][-1]["allowed_newer"] == ["re-upload", "live-file"]
    assert (done["date"], done["date_precision"]) == ("2023-12-19", "day")


@pytest.mark.parametrize("url,reasons", [
    # the upload month, on the archive as on the site, and its other spellings
    (_wb(f"{BDF}/system/files/2005-08/wp33.pdf"), ["re-upload"]),
    (_wb(f"{BDF}/sites/default/files/2005-08/wp33.pdf"), ["re-upload"]),
    (_wb("https://www.bankofcanada.ca/wp-content/uploads/2010/02/wp05-33.pdf"), ["re-upload"]),
    (_wb(f"{BDF}/system/files/2005-07/wp33.pdf"), []),           # the row's own month
    (_wb(f"{BDF}/system/files/2004-12/wp33.pdf"), []),
    (_wb(f"{BDF}/system/files/2005-13/wp33.pdf"), []),           # not a month
    # the name
    (_wb(f"{BDF}/f/wp33_0.pdf"), ["re-upload"]),
    (_wb(f"{BDF}/f/wp33_-_v2.pdf"), ["re-upload"]),
    (_wb(f"{BDF}/f/wp33%20revised.pdf?la=en&hash=1"), ["re-upload"]),
    (_wb("https://www.snb.ch/f/working_paper_2005_03.n.pdf"), []),
    (_wb("https://www.snb.ch/f/working_paper_2005_13.pdf"), []),
    (_wb("https://www.federalreserve.gov/pubs/feds/2005/200533/200533pap.pdf"), []),
    # the site's file
    (f"{BDF}/f/wp33.pdf", ["live-file"]),
])
def test_reasons_of_a_url(tmp_path, url, reasons):
    _, s, _ = _go(tmp_path, url)
    assert _one(s)["outcome"] == ("needs-approval:" + "+".join(reasons) if reasons else "swapped")


def test_captured_late_only_when_no_other_sign(tmp_path):
    late = dict(captured_at="2009-08-01T00:00:00Z", revision_possible=True)
    for name, url, allow, outcome in [
            ("a", _wb(f"{BDF}/f/wp33.pdf"), [], "needs-approval:captured-late"),
            ("b", _wb(f"{BDF}/f/wp33.pdf"), ["captured-late"], "swapped"),
            ("c", _wb(f"{BDF}/f/wp33_0.pdf"), ["captured-late"], "needs-approval:re-upload"),
            ("d", _wb(f"{BDF}/f/wp33_0.pdf"), ["re-upload"], "swapped")]:
        (tmp_path / name).mkdir()
        _, s, _ = _go(tmp_path / name, url, allow=allow, **late)
        assert _one(s)["outcome"] == outcome, name


@pytest.mark.parametrize("key", ["captured_at", "revision_possible", "reference_date"])
def test_missing_evidence_is_suspect(tmp_path, key):
    url = _wb(f"{BDF}/f/wp33.pdf")
    _, s, _ = _go(tmp_path, url, drop=[key])
    assert _one(s)["outcome"] == "needs-approval:evidence-missing"
    assert key in _one(s)["newer_detail"]
    (tmp_path / "ok").mkdir()
    _, s, _ = _go(tmp_path / "ok", url, drop=[key], allow=["evidence-missing"])
    assert _one(s)["outcome"] == "swapped"


def test_no_evidence_line_is_an_error_whatever_is_allowed(tmp_path):
    cfg = _setup(tmp_path, [_row(), _row("d2")])
    url = _wb(f"{BDF}/f/wp33.pdf")
    plan = _plan(tmp_path, [["d1", "paper", f"{url} sha256:{sha(PDF)}", "n"]])
    s = ra.replace_artifacts(cfg, plan, write=True, evidence_path=_evidence(tmp_path, cfg, "d2"),
                             polite=Fetch({url: PDF}), allow_newer=ra.NEWER_REASONS)
    assert _one(s)["outcome"] == "error" and "evidence-missing" in _one(s)["error"]


def test_a_row_dated_to_the_year_is_compared_by_year(tmp_path):
    """Dated 1 January for want of better: an upload in August of that year
    says nothing; one of the next year does. The year is the planner's
    reference (the paper number's), not the row's placeholder."""
    for i, (precision, folder, ref, outcome) in enumerate([
            ("year", "2005-08", "2005-01-01", "swapped"),
            (None, "2005-08", "2005-01-01", "swapped"),
            ("year", "2006-01", "2005-01-01", "needs-approval:re-upload"),
            ("year", "2006-01", "2006-01-01", "swapped"),
            ("month", "2005-08", "2005-01-01", "needs-approval:re-upload")]):
        (tmp_path / str(i)).mkdir()
        _, s, _ = _go(tmp_path / str(i), _wb(f"{BDF}/system/files/{folder}/wp33.pdf"),
                      row={"date": "2005-01-01", "date_precision": precision},
                      reference_date=ref)
        assert _one(s)["outcome"] == outcome, (precision, folder, ref)


def test_row_date_moved_since_the_plan(tmp_path):
    """Moved back, the capture may be out of the window the evidence judged."""
    cfg, s, _ = _go(tmp_path, _wb(f"{BDF}/f/wp33.pdf"), reference_date="2006-07-01",
                    allow=ra.NEWER_REASONS)
    assert _one(s)["outcome"] == "row-changed-since-plan"
    assert _rows(cfg)["d1"]["mime_type"] == "text/html"


@pytest.mark.parametrize("write", [False, True])
def test_retire_onto_a_held_row_waits_with_it(tmp_path, write):
    cfg = _setup(tmp_path, [_row(), _row("t2")])
    url = f"{BDF}/f/wp33.pdf"
    ev = _evidence(tmp_path, cfg, winning_url=url, reference_date="2005-07-01")
    plan = _plan(tmp_path, [["d1", "paper", f"{url} sha256:{sha(PDF)}", "n"],
                            ["t2", "retire", "duplicate-of:d1", "twin"]])
    s = _run(cfg, plan, write=write, evidence=ev)
    assert _one(s, "t2")["outcome"] == "needs-approval:owner"
    assert set(_rows(cfg)) == {"d1", "t2"}
    assert s.needs_approval == {"us": {"lines": 2, "live-file": 1, "owner": 1}}


def test_unknown_reason_is_refused(tmp_path):
    with pytest.raises(ra.PlanError, match="allow-newer"):
        _go(tmp_path, WP933, allow=["anything"])


def test_cli_option_and_exit_code(tmp_path, monkeypatch, capsys):
    """Lines left undone on purpose do not fail the run (like `unresolved`)."""
    cfg = _setup(tmp_path, [_row()])
    url = f"{BDF}/f/wp33.pdf"
    ev = _evidence(tmp_path, cfg, winning_url=url, reference_date="2005-07-01")
    plan = _plan(tmp_path, [["d1", "paper", f"{url} sha256:{sha(PDF)}", "n"]])
    monkeypatch.setattr(cli, "Config", lambda: cfg)
    args = ["replace-artifact", "--plan", str(plan), "--evidence", str(ev)]
    assert cli.main(args) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["needs_approval"] == {"us": {"lines": 1, "live-file": 1}}
    assert "us: 1 line(s) left undone" in out.err and "live-file 1" in out.err
    seen = {}
    monkeypatch.setattr(ra, "replace_artifacts", lambda *a, **kw: seen.update(kw)
                        or ra.ReplaceSummary(dry_run=True, plan="p", csv_path="c"))
    cli.main([*args, "--allow-newer", "live-file", "--allow-newer", "captured-late"])
    assert seen["allow_newer"] == ["live-file", "captured-late"]
    with pytest.raises(SystemExit):
        cli.main([*args, "--allow-newer", "anything"])
    sub_choices = {"re-upload", "live-file", "captured-late", "evidence-missing"}
    assert sub_choices == set(ra.NEWER_REASONS)
