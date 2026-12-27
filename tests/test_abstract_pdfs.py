"""TASK-175: the `abstract-pdfs` planner, end to end on a temporary data root
(fake sites and a fake Wayback index; no network)."""
from __future__ import annotations

import csv
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from cb_corpus.abstract_pdfs import PlanOpts, run_abstract_pdfs
from cb_corpus.abstract_rules import load_rules
from cb_corpus.config import Config
from cb_corpus.http import Fetcher
from cb_corpus.polite import PoliteFetcher
from cb_corpus.sources.wayback import CDX, raw_url
from tests.abstract_pdf_helpers import make_pdf

RULES = load_rules()
FED = "https://www.federalreserve.gov/pubs/feds/2005/200533/"
ABS = "http://www.federalreserve.gov/pubs/feds/2005/200533/200533abs.html"
PAP = FED + "200533pap.pdf"
MOVED = "https://www.federalreserve.gov/econres/feds/files/2005033pap.pdf"
TITLE = "An arbitrage-free three-factor term structure model of long-term yields"
NOW = "2026-12-27T12:00:00Z"


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def paper(version: str, title: str = TITLE) -> bytes:
    return make_pdf([["Finance and Economics Discussion Series 2005-33", title, version]])


class Session:
    """pages: url -> (status, body, headers) ; cdx: target url -> rows | Exception."""

    def __init__(self, pages=None, cdx=None):
        self.pages = dict(pages or {})
        self.cdx = dict(cdx or {})
        self.calls = []
        self.headers = {}

    def get(self, url, timeout=None, allow_redirects=True, stream=False):
        self.calls.append(url)
        if url.startswith(CDX):
            target = parse_qs(urlsplit(url).query)["url"][0]
            ans = self.cdx.get(target, [])
            if isinstance(ans, Exception):
                raise ans
            return _R(200, json.dumps(ans).encode(), {}, url)
        status, body, headers = self.pages.get(url, (404, b"nf", {}))
        return _R(status, body, headers, url)


class _R:
    def __init__(self, status, body, headers, url):
        self.status_code, self._b, self.headers, self.url, self.history = status, body, headers, url, []

    def iter_content(self, chunk_size=65536):
        yield self._b

    def close(self):
        pass


def _page(*links):
    body = "<html><body>" + "".join(f'<a href="{u}">pdf</a>' for u in links) + "</body></html>"
    return (200, body.encode(), {"content-type": "text/html"})


def _setup(tmp_path, rows):
    cfg = Config(data_dir=tmp_path / "data")
    cfg.manifest_dir.mkdir(parents=True, exist_ok=True)
    by_bank = {}
    for row in rows:
        html = f"<html>{row['doc_id']}</html>".encode()
        p = cfg.data_dir / row["local_path"]
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(html)
        row.setdefault("sha256", sha(html))
        row.setdefault("corpus", "central-bank")
        by_bank.setdefault(row["source_code"], []).append(row)
    for bank, rs in by_bank.items():
        cfg.manifest_file(bank).write_text("".join(json.dumps(r) + "\n" for r in rs))
    return cfg


def _fed_row(doc_id="d1", *, number="2005-33", date="2005-07-01", precision="month",
             alt=(PAP,), document_url=ABS, title=TITLE):
    return {"doc_id": doc_id, "source_code": "us", "doc_type": "D1", "title": title,
            "document_url": document_url, "alt_urls": list(alt), "mime_type": "text/html",
            "source_url": f"https://ideas.repec.org/p/fip/fedgfe/{number}.html",
            "date": date, "date_precision": precision, "year": int(date[:4]),
            "local_path": f"raw/us/D1/2005/{doc_id}.html",
            "html_path": f"raw/us/D1/2005/{doc_id}x.html"}


def _run(cfg, session, **opts):
    f = Fetcher(Config(max_retries=1))
    f.session = session
    polite = PoliteFetcher(f, min_delay=0.0, sleep=lambda s: None)
    o = PlanOpts(**{"cache_dir": cfg.reports_dir / "abstract_pdfs" / "cache",
                    "ca_old_forms": "skip", **opts})
    summary = run_abstract_pdfs(cfg, "us", fetcher=polite, rules=RULES, opts=o, now=NOW)
    plan = list(csv.DictReader(open(cfg.reports_dir / "abstract_pdfs" / "us_plan.csv")))
    ev = {json.loads(l)["doc_id"]: json.loads(l)
          for l in open(cfg.reports_dir / "abstract_pdfs" / "us_evidence.jsonl")}
    return summary, plan, ev


def _tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file() and not p.name.endswith(".lock")}


def test_oldest_capture_wins_and_evidence(tmp_path):
    old, new = paper("v1"), paper("v2")
    cfg = _setup(tmp_path, [_fed_row()])
    s = Session(pages={ABS: _page("200533pap.pdf"), PAP: (200, new, {}),
                       raw_url(PAP, "20050801000000"): (200, old, {}),
                       raw_url(PAP, "20090101000000"): (200, new, {})},
                cdx={PAP: [["timestamp", "digest"], ["20090101000000", "B"],
                           ["20050801000000", "A"]]})
    summary, plan, ev = _run(cfg, s)
    assert plan == [{"doc_id": "d1", "action": "paper",
                     "candidates": f"{raw_url(PAP, '20050801000000')} sha256:{sha(old)}",
                     "note": plan[0]["note"]}]
    e = ev["d1"]
    assert e["action"] == "paper" and e["sha256"] == sha(old)
    assert e["original_url"] == PAP and e["winning_url"] == raw_url(PAP, "20050801000000")
    assert e["captured_at"] == "2005-08-01T00:00:00Z"
    assert e["chosen_is_first"] is True and e["capture_payloads"] == 2
    assert e["capture_lag_days"] == 31 and e["revision_possible"] is False
    assert e["row_sha256"] == cfg_row_sha(cfg) and e["row_local_path"] == "raw/us/D1/2005/d1.html"
    assert (cfg.reports_dir / "abstract_pdfs" / "cache" / f"{sha(old)}.pdf").read_bytes() == old
    assert summary["counts"]["paper"] == 1


def cfg_row_sha(cfg):
    return json.loads(cfg.manifest_file("us").read_text().splitlines()[0])["sha256"]


def test_oldest_across_two_url_forms(tmp_path):
    old, new = paper("v1"), paper("v2")
    cfg = _setup(tmp_path, [_fed_row()])
    s = Session(pages={ABS: _page("200533pap.pdf"), PAP: (200, new, {}),
                       raw_url(MOVED, "20060101000000"): (200, old, {}),
                       raw_url(PAP, "20100101000000"): (200, new, {})},
                cdx={PAP: [["timestamp", "digest"], ["20100101000000", "B"]],
                     MOVED: [["timestamp", "digest"], ["20060101000000", "A"]]})
    _, plan, ev = _run(cfg, s)
    assert ev["d1"]["winning_url"] == raw_url(MOVED, "20060101000000")
    assert ev["d1"]["original_url"] == MOVED


def test_older_capture_failing_title_sets_review(tmp_path):
    retitled, good = paper("v1", "A three-factor model, early draft"), paper("v2")
    cfg = _setup(tmp_path, [_fed_row()])
    s = Session(pages={ABS: _page("200533pap.pdf"), PAP: (200, good, {}),
                       raw_url(PAP, "20050801000000"): (200, retitled, {}),
                       raw_url(PAP, "20070101000000"): (200, good, {})},
                cdx={PAP: [["timestamp", "digest"], ["20050801000000", "A"],
                           ["20070101000000", "B"]]})
    _, _, ev = _run(cfg, s)
    e = ev["d1"]
    assert e["older_capture_rejected"] is True and e["review"] is True
    assert e["chosen_is_first"] is False and e["captured_at"].startswith("2007")


def test_cdx_error_is_wayback_unavailable_not_live(tmp_path):
    cfg = _setup(tmp_path, [_fed_row()])
    s = Session(pages={ABS: _page("200533pap.pdf"), PAP: (200, paper("v2"), {})},
                cdx={PAP: RuntimeError("archive.org down")})
    summary, plan, ev = _run(cfg, s)
    assert plan == []
    assert ev["d1"]["action"] == "unresolved" and ev["d1"]["reason"] == "wayback-unavailable"
    assert summary["degraded"] is True


def test_zero_captures_uses_live_with_flag(tmp_path):
    live = paper("v2")
    cfg = _setup(tmp_path, [_fed_row(date="1990-01-01", precision="day")])
    s = Session(pages={ABS: _page("200533pap.pdf"), PAP: (200, live, {})})
    _, plan, ev = _run(cfg, s)
    e = ev["d1"]
    assert e["winning_url"] == PAP and e["captured_at"] == NOW and e["capture_payloads"] == 0
    assert e["revision_possible"] is True


def test_live_fallback_never(tmp_path):
    cfg = _setup(tmp_path, [_fed_row()])
    s = Session(pages={ABS: _page("200533pap.pdf"), PAP: (200, paper("v2"), {})})
    _, plan, ev = _run(cfg, s, live_fallback="never")
    assert plan == [] and ev["d1"]["reason"] == "no-capture"


def test_reference_date_uses_number_year_when_precision_none(tmp_path):
    row = _fed_row(date="2011-12-01", precision=None)          # wrong placeholder date
    cfg = _setup(tmp_path, [row])
    s = Session(pages={ABS: _page("200533pap.pdf"), PAP: (200, paper("v2"), {}),
                       raw_url(PAP, "20070101000000"): (200, paper("v1"), {})},
                cdx={PAP: [["timestamp", "digest"], ["20070101000000", "A"]]})
    _, _, ev = _run(cfg, s)
    assert ev["d1"]["reference_date"] == "2005-01-01"
    assert ev["d1"]["revision_possible"] is True               # 2 years after 2005


def test_unresolved_rows_only_in_evidence_and_no_write_under_raw_or_manifest(tmp_path):
    cfg = _setup(tmp_path, [_fed_row(alt=())])
    before = {k: v for k, v in _tree(cfg.data_dir).items() if not k.startswith("reports/")}
    s = Session(pages={ABS: _page("other1999pap.pdf")})
    _, plan, ev = _run(cfg, s)
    assert plan == [] and ev["d1"]["reason"] == "no-matching-pdf"
    after = {k: v for k, v in _tree(cfg.data_dir).items() if not k.startswith("reports/")}
    assert after == before


def test_row_file_mismatch(tmp_path):
    cfg = _setup(tmp_path, [_fed_row()])
    (cfg.data_dir / "raw/us/D1/2005/d1.html").write_bytes(b"changed")
    _, plan, ev = _run(cfg, Session())
    assert ev["d1"]["reason"] == "row-file-mismatch" and plan == []


def test_duplicate_retire_first(tmp_path):
    owner = {"doc_id": "own", "source_code": "us", "doc_type": "D1", "title": TITLE,
             "document_url": PAP, "alt_urls": [], "mime_type": "application/pdf",
             "source_url": "https://ideas.repec.org/p/fip/fedgfe/2005-33.html",
             "local_path": "raw/us/D1/2005/own.pdf", "date": "2005-07-01", "year": 2005}
    cfg = _setup(tmp_path, [_fed_row(), owner])
    s = Session()
    _, plan, ev = _run(cfg, s)
    assert plan[0]["action"] == "retire" and plan[0]["candidates"] == "duplicate-of:own"
    assert ev["d1"]["match"] == "url" and ev["d1"]["review"] is False
    assert not any(u.startswith(CDX) for u in s.calls)        # nothing fetched for it


def test_sha_of_existing_row_is_retire(tmp_path):
    pdf = paper("v2")
    owner = {"doc_id": "own", "source_code": "us", "doc_type": "D1", "title": "Other",
             "document_url": "https://x.example/other.pdf", "alt_urls": [],
             "mime_type": "application/pdf", "sha256": sha(pdf),
             "source_url": "", "local_path": "raw/us/D1/2005/own.pdf", "year": 2005}
    cfg = _setup(tmp_path, [_fed_row(), owner])
    s = Session(pages={ABS: _page("200533pap.pdf"), PAP: (200, pdf, {})})
    _, plan, ev = _run(cfg, s)
    assert plan[0]["action"] == "retire" and ev["d1"]["match"] == "sha"


def test_robots_disallowed_row_listed(tmp_path):
    cfg = _setup(tmp_path, [_fed_row(alt=())])
    s = Session(pages={"http://www.federalreserve.gov/robots.txt":
                       (200, b"User-agent: *\nDisallow: /pubs/\n", {})})
    _, plan, ev = _run(cfg, s)
    assert plan == [] and ev["d1"]["reason"] == "robots-disallowed"


def test_found_date_reported_not_applied(tmp_path):
    cfg = _setup(tmp_path, [_fed_row()])
    s = Session(pages={ABS: _page("200533pap.pdf"), PAP: (200, paper("v2"), {})})
    _run(cfg, s)
    row = json.loads(cfg.manifest_file("us").read_text().splitlines()[0])
    assert row["date"] == "2005-07-01"


def test_dead_candidates_use_render_fallback(tmp_path):
    rba = {"doc_id": "r1", "source_code": "au", "doc_type": "D1", "title": "Monetary Rules",
           "document_url": "https://www.rba.gov.au/publications/rdp/1979/7903.html",
           "alt_urls": [], "mime_type": "text/html", "date": "1979-09-01", "year": 1979,
           "source_url": "https://ideas.repec.org/p/rba/rbardp/rdp7903.html",
           "local_path": "raw/au/D1/1979/r1.html"}
    cfg = _setup(tmp_path, [rba])
    base = "https://www.rba.gov.au/publications/rdp/1979/7903/"
    abstract = (200, b'<html><a href="/publications/rdp/1979/7903/">View the Paper</a></html>', {})
    paper_page = (200, (b'<html><a href="/publications/rdp/1979/pdf/rdp7903.pdf">PDF</a>'
                        b'<a href="introduction.html">Intro</a></html>'), {})
    s = Session(pages={rba["document_url"]: abstract, base: paper_page})
    f = Fetcher(Config(max_retries=1))
    f.session = s
    polite = PoliteFetcher(f, min_delay=0.0, sleep=lambda x: None)
    run_abstract_pdfs(cfg, "au", fetcher=polite, rules=RULES,
                      opts=PlanOpts(cache_dir=None, ca_old_forms="skip"), now=NOW)
    plan = list(csv.DictReader(open(cfg.reports_dir / "abstract_pdfs" / "au_plan.csv")))
    assert plan[0]["action"] == "render-sections"
    assert plan[0]["candidates"] == f"{base} {base}introduction.html"


def test_twins_in_plan(tmp_path):
    pdf = paper("v2")
    a = _fed_row("a1")
    b = _fed_row("b1", number="2005-33", date="2005-08-01")
    cfg = _setup(tmp_path, [a, b])
    s = Session(pages={ABS: _page("200533pap.pdf"), PAP: (200, pdf, {})})
    _, plan, ev = _run(cfg, s)
    assert [(p["doc_id"], p["action"]) for p in plan] == [("a1", "paper"), ("b1", "retire")]
    assert plan[1]["candidates"] == "duplicate-of:a1"


@pytest.mark.parametrize("bad", [{"min_delay": -1}, {"live_fallback": "sometimes"}])
def test_bad_options_refused(bad):
    with pytest.raises(ValueError):
        PlanOpts(**bad)


def test_cli_wires_options(tmp_path, monkeypatch):
    from cb_corpus import cli
    seen = {}

    def fake_run(cfg, bank, *, fetcher, rules, opts, doc_ids=None, now=None):
        seen.update(bank=bank, opts=opts, doc_ids=doc_ids, delay=fetcher.min_delay)
        return {"rows": 0, "counts": {}, "unresolved": {}, "plan": "p", "degraded": True}

    monkeypatch.setattr("cb_corpus.abstract_pdfs.run_abstract_pdfs", fake_run)
    ids = tmp_path / "ids.txt"
    ids.write_text("ABC\n\ndef\n")
    rc = cli.main(["abstract-pdfs", "--bank", "us", "--doc-ids", str(ids), "--min-delay", "3",
                   "--live-fallback", "never", "--no-cache", "--ca-old-forms", "skip"])
    assert rc == 3
    assert seen["bank"] == "us" and seen["doc_ids"] == {"abc", "def"} and seen["delay"] == 3.0
    assert seen["opts"].live_fallback == "never" and seen["opts"].cache_dir is None
    assert cli.main(["abstract-pdfs", "--bank", "us", "--title-min-overlap", "2"]) == 1


def test_unreadable_capture_never_falls_back_to_live(tmp_path):
    cfg = _setup(tmp_path, [_fed_row()])
    s = Session(pages={ABS: _page("200533pap.pdf"), PAP: (200, paper("v2"), {}),
                       raw_url(PAP, "20050801000000"): (503, b"", {})},
                cdx={PAP: [["timestamp", "digest"], ["20050801000000", "A"]]})
    summary, plan, ev = _run(cfg, s)
    assert plan == [] and ev["d1"]["reason"] == "wayback-unavailable"
    assert summary["degraded"] is True


def test_dead_older_capture_sets_review(tmp_path):
    cfg = _setup(tmp_path, [_fed_row()])
    s = Session(pages={ABS: _page("200533pap.pdf"), PAP: (200, paper("v2"), {}),
                       raw_url(PAP, "20050801000000"): (404, b"", {}),
                       raw_url(PAP, "20060101000000"): (200, paper("v1"), {})},
                cdx={PAP: [["timestamp", "digest"], ["20050801000000", "A"],
                           ["20060101000000", "B"]]})
    _, plan, ev = _run(cfg, s)
    assert ev["d1"]["action"] == "paper" and ev["d1"]["review"] is True
    assert ev["d1"]["older_capture_dead"] is True


def test_non_dead_failure_never_renders_the_fallback(tmp_path):
    rba = {"doc_id": "r1", "source_code": "au", "doc_type": "D1", "title": "Monetary Rules",
           "document_url": "https://www.rba.gov.au/publications/rdp/1979/7903.html",
           "alt_urls": [], "mime_type": "text/html", "date": "1979-09-01", "year": 1979,
           "source_url": "https://ideas.repec.org/p/rba/rbardp/rdp7903.html",
           "local_path": "raw/au/D1/1979/r1.html"}
    cfg = _setup(tmp_path, [rba])
    base = "https://www.rba.gov.au/publications/rdp/1979/7903/"
    s = Session(pages={
        rba["document_url"]: (200, b'<a href="/publications/rdp/1979/7903/">View the Paper</a>', {}),
        base: (200, b'<a href="/publications/rdp/1979/pdf/rdp7903.pdf">PDF</a>'
                    b'<a href="introduction.html">I</a>', {}),
        "https://www.rba.gov.au/publications/rdp/1979/pdf/rdp7903.pdf": (503, b"", {})})
    f = Fetcher(Config(max_retries=1))
    f.session = s
    polite = PoliteFetcher(f, min_delay=0.0, sleep=lambda x: None)
    summary = run_abstract_pdfs(cfg, "au", fetcher=polite, rules=RULES,
                                opts=PlanOpts(cache_dir=None, ca_old_forms="skip"), now=NOW)
    ev = json.loads(open(cfg.reports_dir / "abstract_pdfs" / "au_evidence.jsonl").readline())
    assert ev["action"] == "unresolved" and ev["reason"].startswith("fetch-failed")
    assert summary["degraded"] is True


def test_one_bad_row_does_not_lose_the_run(tmp_path, monkeypatch):
    from cb_corpus import abstract_pdfs as ap
    cfg = _setup(tmp_path, [_fed_row("a1"), _fed_row("b1")])
    real = ap.resolve

    def flaky(row, number, ctx):
        if row["doc_id"] == "a1":
            raise ValueError("Invalid IPv6 URL")
        return real(row, number, ctx)
    monkeypatch.setattr(ap, "resolve", flaky)
    s = Session(pages={ABS: _page("200533pap.pdf"), PAP: (200, paper("v2"), {})})
    summary, plan, ev = _run(cfg, s)
    assert ev["a1"]["reason"] == "planner-error:ValueError"
    assert ev["b1"]["action"] == "paper" and summary["degraded"] is True


def test_unknown_bank_is_refused(tmp_path):
    cfg = _setup(tmp_path, [_fed_row()])
    f = Fetcher(Config(max_retries=1))
    f.session = Session()
    with pytest.raises(ValueError):
        run_abstract_pdfs(cfg, "zz", fetcher=PoliteFetcher(f, min_delay=0), rules=RULES,
                          opts=PlanOpts(cache_dir=None), now=NOW)


def test_subset_run_does_not_overwrite_the_bank_plan(tmp_path):
    cfg = _setup(tmp_path, [_fed_row()])
    f = Fetcher(Config(max_retries=1))
    f.session = Session()
    run_abstract_pdfs(cfg, "us", fetcher=PoliteFetcher(f, min_delay=0, sleep=lambda x: None),
                      rules=RULES, opts=PlanOpts(cache_dir=None, ca_old_forms="skip"),
                      doc_ids={"d1"}, now=NOW)
    assert (cfg.reports_dir / "abstract_pdfs" / "us_subset_plan.csv").exists()
    assert not (cfg.reports_dir / "abstract_pdfs" / "us_plan.csv").exists()


def test_planner_output_runs_through_replace_artifact(tmp_path):
    """End to end on one data root: plan + evidence + cache -> dry run ->
    write -> rerun."""
    from cb_corpus import replace_artifact as ra
    old = paper("v1")
    cfg = _setup(tmp_path, [_fed_row()])
    s = Session(pages={ABS: _page("200533pap.pdf"), PAP: (200, paper("v2"), {}),
                       raw_url(PAP, "20050801000000"): (200, old, {})},
                cdx={PAP: [["timestamp", "digest"], ["20050801000000", "A"]]})
    _run(cfg, s)
    out = cfg.reports_dir / "abstract_pdfs"
    kw = dict(evidence_path=out / "us_evidence.jsonl", cache_dir=out / "cache", now=NOW)
    dry = ra.replace_artifacts(cfg, out / "us_plan.csv", write=False, **kw)
    assert dry.counts == {"would-swap": 1}
    wet = ra.replace_artifacts(cfg, out / "us_plan.csv", write=True, **kw)
    assert wet.counts == {"swapped": 1}
    again = ra.replace_artifacts(cfg, out / "us_plan.csv", write=True, **kw)
    assert again.counts == {"already-fixed": 1}
    row = json.loads(cfg.manifest_file("us").read_text().splitlines()[0])
    assert row["sha256"] == sha(old) and row["artifact_captured_at"] == "2005-08-01T00:00:00Z"
    assert row["date"] == "2005-07-01"
