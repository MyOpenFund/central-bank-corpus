"""Rows sharing one document URL, and their retire plan (TASK-78).

Before #14 (2026-08) an ECB page found under `https://www.ecb.europa.eu//...`
and again under `.../` got two doc_ids (DocRecord.doc_id hashes the raw URL):
58 such pairs in the synced manifests (40 C2 interviews, 15 D3 blog posts,
3 working papers from the RePEc leak fixed in #64). `url-duplicates` finds
every group of rows whose `document_url` is one URL after normalize_url,
names the row to keep, and writes a `replace-artifact` plan retiring the
others onto it. `retire` accepts an HTML owner only for such a row: same URL,
so the reason it refuses HTML owners (a shared error page absorbing unrelated
URLs) cannot apply, and nothing new is stamped on it.
"""
from __future__ import annotations

import csv
import json

import pytest

from cb_corpus.cli import main
from cb_corpus.config import Config
from cb_corpus.replace_artifact import load_plan, replace_artifacts
from cb_corpus.url_duplicates import find_url_duplicates, write_plan
from tests.test_replace_artifact import (GOOD, GOOD2, OWNER, FakeFetcher, _file, _one,
                                         _plan, _row, _rows, _setup, _tree, sha)

ECB = "https://www.ecb.europa.eu"
IV = "/press/inter/date/2019/html/ecb.in191216~8014b1bae6.en.html"
HTML_A = b"<html><body>Interview, version seen in 2019</body></html>" + b" " * 2000
HTML_B = b"<html><body>Interview, version seen in 2026</body></html>" + b" " * 2000


def _html_row(doc_id, url, html, retired_duplicates=None, **kw):
    """A rendered HTML row: sha256 of the stored HTML, a PDF render at local_path."""
    r = _row(doc_id, "ecb", content=html, doc_type="C2", document_url=url,
             html_path=f"raw/ecb/C2/2019/{doc_id}.html", **kw)
    r["sha256"] = sha(html)
    if retired_duplicates is not None:
        r["retired_duplicates"] = retired_duplicates
    return r


def _html_setup(tmp_path, rows_html):
    cfg = _setup(tmp_path, [(r, OWNER) for r, _ in rows_html])   # the PDF renders
    for r, html in rows_html:
        p = cfg.data_dir / r["html_path"]
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(html)
    return cfg


def _pair(tmp_path, **ghost_kw):
    ghost = _html_row("ghost", ECB + "/" + IV, HTML_A, **ghost_kw)    # the // spelling
    owner = _html_row("owner", ECB + IV, HTML_B,
                      source_url=ECB + "/press/inter/html/index.en.html")
    owner["title"] = "Interview with NOS Nieuwsuur"
    return ghost, owner, _html_setup(tmp_path, [(ghost, HTML_A), (owner, HTML_B)])


# -- detection --------------------------------------------------------------------

def test_finds_the_pair_and_keeps_the_single_slash_row(tmp_path):
    _, _, cfg = _pair(tmp_path)
    groups = find_url_duplicates(cfg)
    assert [(g.keep, g.retire, g.rule) for g in groups] == [("owner", ["ghost"], "single-slash")]


def test_a_native_row_is_kept_over_a_repec_one(tmp_path):
    native = _row("native", "ecb", content=GOOD, document_url=ECB + "/pub/pdf/scpwps/ecb.wp3250~d5.en.pdf")
    native["provenance"] = "bank_site"
    repec = _row("repec", "ecb", content=GOOD2,
                 document_url=ECB + "/pub/pdf/scpwps/ecb.wp3250~d5.en.pdf".replace("/pub", "//pub", 1))
    repec["provenance"] = "repec_discovery"
    cfg = _setup(tmp_path, [(repec, GOOD2), (native, GOOD)])
    (g,) = find_url_duplicates(cfg)
    assert (g.keep, g.retire) == ("native", ["repec"])


def test_no_rule_decides_and_the_group_is_left_out_of_the_plan(tmp_path):
    a = _row("a", "ecb", content=GOOD, document_url=ECB + "//x/a.pdf")
    b = _row("b", "ecb", content=GOOD2, document_url=ECB + "/x//a.pdf")
    cfg = _setup(tmp_path, [(a, GOOD), (b, GOOD2)])
    (g,) = find_url_duplicates(cfg)
    assert g.keep is None and g.rule == "undecided"
    plan = write_plan([g], tmp_path / "plan.csv")
    assert plan == 0
    assert list(csv.DictReader((tmp_path / "plan.csv").open())) == []


def test_alt_urls_and_distinct_urls_are_not_duplicates(tmp_path):
    a = _row("a", "ecb", content=GOOD, document_url=ECB + "/x/a.pdf",
             alt_urls=[ECB + "/x/shared.pdf"])
    b = _row("b", "ecb", content=GOOD2, document_url=ECB + "/x/b.pdf",
             alt_urls=[ECB + "/x/shared.pdf"])
    cfg = _setup(tmp_path, [(a, GOOD), (b, GOOD2)])
    assert find_url_duplicates(cfg) == []


@pytest.mark.parametrize("other", ["bank", "doc_type"])
def test_a_group_across_banks_or_types_is_undecided(tmp_path, other):
    # One raw URL under two banks or doc types is two doc_ids too, but which
    # row is right is a judgement no rule here can make.
    a = _row("a", "ecb", content=GOOD, document_url="https://x.org//p.pdf")
    b = _row("b", "fr" if other == "bank" else "ecb", content=GOOD2,
             document_url="https://x.org/p.pdf", doc_type="D2" if other == "doc_type" else "D1")
    cfg = _setup(tmp_path, [(a, GOOD), (b, GOOD2)])
    (g,) = find_url_duplicates(cfg)
    assert (g.keep, g.rule, g.retire) == (None, "undecided", [])


def test_cli_writes_the_report_and_a_plan_that_replace_artifact_reads(tmp_path, monkeypatch,
                                                                       capsys):
    _, _, cfg = _pair(tmp_path)
    monkeypatch.setattr("cb_corpus.cli.Config", lambda *a, **k: cfg)
    plan = tmp_path / "plan.csv"
    assert main(["url-duplicates", "--plan", str(plan)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"groups": 1, "rows_to_retire": 1, "undecided": 0,
                   "report": str(cfg.reports_dir / "url_duplicates.csv"), "plan": str(plan)}
    (p,) = load_plan(plan)
    assert (p.doc_id, p.action, p.candidates) == ("ghost", "retire", ["duplicate-of:owner"])
    report = list(csv.DictReader((cfg.reports_dir / "url_duplicates.csv").open()))
    assert {(r["doc_id"], r["role"]) for r in report} == {("owner", "keep"), ("ghost", "retire")}


# -- retire onto an HTML owner with the same URL -----------------------------------

def test_retire_onto_an_html_owner_with_the_same_url(tmp_path):
    ghost, owner, cfg = _pair(tmp_path)
    s = replace_artifacts(cfg, _plan(tmp_path, [["ghost", "retire", "duplicate-of:owner", "n"]]),
                          write=True, fetcher=FakeFetcher(), now="2026-12-23T00:00:00+00:00")
    assert _one(s, "ghost")["outcome"] == "retired"
    rows = _rows(cfg)
    assert set(rows) == {"owner"}
    o = rows["owner"]
    assert o.get("alt_urls") == [] and "alt_source_urls" not in o     # nothing to stamp
    assert [e["doc_id"] for e in o["retired_duplicates"]] == ["ghost"]
    assert o["retired_duplicates"][0]["previous_sha256"] == sha(HTML_A)
    assert not _file(cfg, ghost).exists() and not (cfg.data_dir / ghost["html_path"]).exists()
    assert (cfg.orphans_dir / "ecb/C2/2019/ghost.html").read_bytes() == HTML_A
    assert (cfg.data_dir / owner["html_path"]).read_bytes() == HTML_B
    # A rerun is idempotent.
    s2 = replace_artifacts(cfg, _plan(tmp_path, [["ghost", "retire", "duplicate-of:owner", "n"]],
                                      "p2.csv"), write=True, fetcher=FakeFetcher())
    assert _one(s2, "ghost")["outcome"] == "already-retired"


def test_dry_run_onto_an_html_owner_writes_nothing(tmp_path):
    _, _, cfg = _pair(tmp_path)
    before = _tree(cfg.data_dir)
    s = replace_artifacts(cfg, _plan(tmp_path, [["ghost", "retire", "duplicate-of:owner", "n"]]),
                          write=False, fetcher=FakeFetcher())
    assert _one(s, "ghost")["outcome"] == "would-retire"
    assert {k: v for k, v in _tree(cfg.data_dir).items() if not k.startswith("reports/")} == before


@pytest.mark.parametrize("case", ["other-url", "ghost-alt", "ghost-source", "bad-hash",
                                  "no-html"])
def test_retire_onto_an_html_owner_is_refused_otherwise(tmp_path, case):
    kw = {}
    if case == "ghost-alt":
        kw["alt_urls"] = [ECB + "/mirror/interview.html"]
    if case == "ghost-source":
        kw["source_url"] = ECB + "/press/inter/date/2019/html/index.en.html"
    ghost, owner, cfg = _pair(tmp_path, **kw)
    if case == "other-url":
        ghost["document_url"] = ECB + "/press/inter/date/2019/html/other.en.html"
    if case == "bad-hash":
        (cfg.data_dir / owner["html_path"]).write_bytes(b"<html>changed</html>")
    if case == "no-html":
        (cfg.data_dir / owner["html_path"]).unlink()
    cfg.manifest_file("ecb").write_text("".join(json.dumps(r) + "\n" for r in (ghost, owner)))
    before = _tree(cfg.data_dir)
    s = replace_artifacts(cfg, _plan(tmp_path, [["ghost", "retire", "duplicate-of:owner", "n"]]),
                          write=True, fetcher=FakeFetcher())
    r = _one(s, "ghost")
    assert r["outcome"] == "error", r
    assert {k: v for k, v in _tree(cfg.data_dir).items() if not k.startswith("reports/")} == before


def test_the_pdf_rule_is_unchanged_for_a_pdf_owner(tmp_path):
    # A real PDF owner still takes the retired row's URLs, as before.
    ghost = _row("ghost", "ecb", content=GOOD2, document_url=ECB + "//pub/pdf/x.pdf",
                 source_url="https://ideas.repec.org/p/ecb/ecbwps/1.html")
    owner = _row("owner", "ecb", content=GOOD, document_url=ECB + "/pub/pdf/x.pdf")
    cfg = _setup(tmp_path, [(ghost, GOOD2), (owner, GOOD)])
    s = replace_artifacts(cfg, _plan(tmp_path, [["ghost", "retire", "duplicate-of:owner", "n"]]),
                          write=True, fetcher=FakeFetcher())
    assert _one(s, "ghost")["outcome"] == "retired"
    assert _rows(cfg)["owner"]["alt_source_urls"] == ["https://ideas.repec.org/p/ecb/ecbwps/1.html"]


def test_an_owner_gone_after_the_checks_stops_the_retire(tmp_path, monkeypatch):
    # Another writer removes the owner row between the snapshot and the audit:
    # the retire must stop before moving anything (the PDF path does, through
    # its stamp; the HTML path stamps nothing, so the audit merge says it).
    import cb_corpus.replace_artifact as ra
    from cb_corpus.storage import remove_rows_locked
    ghost, owner, cfg = _pair(tmp_path)
    real = ra._Run._html_owner_files

    def then_vanish(self, *a, **k):
        files = real(self, *a, **k)
        remove_rows_locked(cfg, {"ecb": ["owner"]})
        return files
    monkeypatch.setattr(ra._Run, "_html_owner_files", then_vanish)
    s = replace_artifacts(cfg, _plan(tmp_path, [["ghost", "retire", "duplicate-of:owner", "n"]]),
                          write=True, fetcher=FakeFetcher())
    r = _one(s, "ghost")
    assert r["outcome"] == "error" and "owner" in r["error"]
    assert set(_rows(cfg)) == {"ghost"}
    assert _file(cfg, ghost).exists() and (cfg.data_dir / ghost["html_path"]).exists()


def test_the_report_compares_html_with_html_for_an_html_owner(tmp_path):
    _, _, cfg = _pair(tmp_path)
    s = replace_artifacts(cfg, _plan(tmp_path, [["ghost", "retire", "duplicate-of:owner", "n"]]),
                          write=False, fetcher=FakeFetcher())
    r = _one(s, "ghost")
    assert (r["old_size"], r["old_sha256"]) == (len(HTML_A), sha(HTML_A))
    assert (r["new_size"], r["new_sha256"]) == (len(HTML_B), sha(HTML_B))


def test_an_html_owner_whose_rendered_pdf_is_bad_is_refused(tmp_path):
    from tests.test_replace_artifact import TRUNCATED
    _, owner, cfg = _pair(tmp_path)
    _file(cfg, owner).write_bytes(TRUNCATED)
    s = replace_artifacts(cfg, _plan(tmp_path, [["ghost", "retire", "duplicate-of:owner", "n"]]),
                          write=True, fetcher=FakeFetcher())
    r = _one(s, "ghost")
    assert r["outcome"] == "error" and "rendered PDF" in r["error"]


def test_a_chained_retire_onto_an_html_owner_carries_the_audit(tmp_path):
    entry = {"doc_id": "older", "document_url": ECB + "/" + IV, "source_url": "",
             "previous_sha256": "", "at": "t", "note": "earlier"}
    ghost, owner, cfg = _pair(tmp_path, retired_duplicates=[entry])
    cfg.manifest_file("ecb").write_text("".join(json.dumps(r) + "\n" for r in (ghost, owner)))
    s = replace_artifacts(cfg, _plan(tmp_path, [["ghost", "retire", "duplicate-of:owner", "n"]]),
                          write=True, fetcher=FakeFetcher())
    assert _one(s, "ghost")["outcome"] == "retired"
    assert [e["doc_id"] for e in _rows(cfg)["owner"]["retired_duplicates"]] == ["ghost", "older"]
