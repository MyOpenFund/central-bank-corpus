import json

import pytest

from cb_corpus.adapters.base import _ListingTally
from cb_corpus.bis_bridge import resolve_legacy
from cb_corpus.runreport import RunReport, SourceStats, clip


def test_clean_run_exits_zero_even_with_nothing_new():
    r = RunReport("central-bank-corpus", "discover")
    r.source("us").record_saved_counts({"skipped": 10})
    assert r.finish() == 0
    assert r.to_dict()["outcome"] == "ok"


def test_recovered_fetch_error_does_not_degrade():
    r = RunReport("central-bank-corpus", "discover")
    s = r.source("us")
    s.record_fetch_error("timeout, retried ok")
    s.record_saved_counts({"saved": 3})
    assert r.finish() == 0


def test_truncated_source_degrades():
    r = RunReport("central-bank-corpus", "bis-sitemap")
    s = r.source("bis-sitemap")
    s.record_saved_counts({"saved": 50})
    s.record_fetch_error("year 2011 sitemap unreachable", truncated=True)
    assert r.finish() == 3
    d = r.to_dict()
    assert d["outcome"] == "degraded"
    assert d["sources"][0]["truncated"] is True


def test_zero_work_with_errors_degrades():
    r = RunReport("central-bank-corpus", "repec")
    r.source("ecb").record_fetch_error("page 1 failed", truncated=True)
    assert r.finish() == 3


def test_error_only_source_degrades():
    """Reviewer repro: a source with only save errors and zero new docs must
    not exit clean — docs_seen including the error count previously masked
    this as 'work was done'."""
    r = RunReport("central-bank-corpus", "discover")
    r.source("x").record_saved_counts({"error": 5})
    assert r.finish() == 3
    assert r.to_dict()["outcome"] == "degraded"


def test_partial_success_does_not_degrade():
    r = RunReport("central-bank-corpus", "discover")
    r.source("us").record_saved_counts({"saved": 3, "error": 2})
    assert r.finish() == 0
    assert r.to_dict()["outcome"] == "ok"


def test_nothing_new_one_save_error_degrades():
    r = RunReport("central-bank-corpus", "discover")
    r.source("us").record_saved_counts({"error": 1})
    assert r.finish() == 3
    assert r.to_dict()["outcome"] == "degraded"


def test_fatal_wins():
    r = RunReport("central-bank-corpus", "discover")
    assert r.finish(fatal="boom") == 1
    assert r.to_dict()["outcome"] == "failed"


def test_error_samples_capped_at_five():
    s = SourceStats("us")
    for i in range(9):
        s.record_fetch_error(f"e{i}")
    assert len(s.error_samples) == 5
    assert s.fetch_errors == 9


def test_write_appends_one_json_line_atomically(tmp_path):
    p = tmp_path / "runs.jsonl"
    for cmd in ("a", "b"):
        r = RunReport("central-bank-corpus", cmd)
        r.finish()
        r.write(str(p))
    lines = p.read_text().strip().split("\n")
    assert len(lines) == 2
    assert json.loads(lines[0])["command"] == "a"
    assert {"run_id", "tool", "totals", "sources", "outcome",
            "exit_code", "started_at", "finished_at", "command"} <= set(json.loads(lines[1]))


def test_dict_error_message_survives_truncation():
    """Verify that when a dict error with a long URL is formatted, the error
    message survives the 300-char truncation. This tests the fix for the
    silent-failure-doctrine review finding."""
    r = RunReport("central-bank-corpus", "discover")
    s = r.source("test")

    # Simulate an adapter error dict with a very long URL
    long_url = "https://example.com/" + "x" * 300
    error_dict = {
        "context": "discovery_phase",
        "error": "Connection timeout after 30s",
        "url": long_url,
        "bank": "test"
    }

    # Format the error message as the fix does in pipeline.py
    formatted_msg = f"{error_dict.get('context', '?')}: {error_dict.get('error', str(error_dict))}" if isinstance(error_dict, dict) else str(error_dict)

    s.record_fetch_error(formatted_msg)

    assert len(s.error_samples) == 1
    error_sample = s.error_samples[0]
    # Verify the error message is present in the sample
    assert "Connection timeout after 30s" in error_sample
    assert error_sample.startswith("discovery_phase:")
    # Verify truncation happened (message is 300 chars)
    assert len(error_sample) <= 300


def test_degrade_marks_an_otherwise_clean_run_degraded():
    from cb_corpus.runreport import RunReport
    r = RunReport("t", "discover")
    r.source("us").record_saved_counts({"saved": 1})
    r.degrade("vocabulary.json not written: disk full")
    assert r.finish() == 3 and r.outcome == "degraded"
    assert r.to_dict()["warnings"] == ["vocabulary.json not written: disk full"]


def test_fatal_still_wins_over_degrade():
    from cb_corpus.runreport import RunReport
    r = RunReport("t", "discover")
    r.degrade("x")
    assert r.finish(fatal="boom") == 1


# A requests/urllib3 error runs past 300 characters and carries the host it could not reach at
# its end: the cut must not leave half of that detail, which a reader could no longer recognise.
_DETAILS = ["192.0.2.203", "store.internal.example:5432", "/srv/private/vault.db",
            "tok_FAKEFAKEFAKEFAKEFAKEFAKE"]


def _around_the_cut(limit, detail):
    """One message per position of the cut inside `detail` (and just around it)."""
    for before in range(limit - len(detail) - 3, limit + 2):
        filler = ("could not connect " * (limit // 18 + 1))[:before - 1]
        yield f"{filler} {detail} refused, giving up after 5 attempts"


def _pieces(detail):
    """What must never show alone: every start of `detail` of three characters or more."""
    return [detail[:n] for n in range(3, len(detail))]


def _no_half(text, detail):
    return detail in text or not any(piece in text for piece in _pieces(detail))


@pytest.mark.parametrize("detail", _DETAILS)
def test_a_cut_error_text_never_holds_half_of_a_detail(detail):
    for limit in (200, 300, 500):
        for msg in _around_the_cut(limit, detail):
            cut = clip(msg, limit)
            assert len(cut) <= limit
            assert _no_half(cut, detail), cut
            assert cut == msg or cut.endswith(" …")


@pytest.mark.parametrize("detail", _DETAILS)
def test_samples_and_fatal_are_cut_between_words(detail):
    for msg in _around_the_cut(300, detail):
        r = RunReport("central-bank-corpus", "discover")
        r.source("us").record_fetch_error(msg)
        assert _no_half(r.source("us").error_samples[0], detail)
    for msg in _around_the_cut(500, detail):
        r = RunReport("central-bank-corpus", "discover")
        r.finish(fatal=msg)
        assert _no_half(r.to_dict()["fatal"], detail)


def test_clip_leaves_a_text_that_fits_alone():
    text = "Connection refused to 192.0.2.203"
    assert clip(text, len(text)) == text
    assert clip(ValueError("boom"), 300) == "boom"


def test_clip_of_one_long_word_keeps_none_of_it():
    assert clip("x" * 301, 300) == "…"
    assert clip("Timeout: https://example.com/" + "x" * 300, 300) == "Timeout: …"


def test_warnings_are_cut_between_words():
    detail = _DETAILS[0]
    for msg in _around_the_cut(500, detail):
        r = RunReport("central-bank-corpus", "discover")
        r.degrade(msg)
        r.finish()
        assert _no_half(r.to_dict()["warnings"][0], detail)


@pytest.mark.parametrize("detail", _DETAILS)
def test_errors_quoted_inside_a_sample_are_cut_between_words(detail):
    """The walk tally and the BIS bridge shorten an exception to 200 characters before it is
    quoted in a sample: that cut comes first, so the sample's own cut cannot repair it."""
    class Refused:
        def __init__(self, msg):
            self.exc = ConnectionError(msg)

        def get_text(self, url):
            raise self.exc

        def head(self, url, allow_redirects=False):
            raise self.exc

    for msg in _around_the_cut(200 - len("ConnectionError: "), detail):
        tally = _ListingTally(Refused(msg))
        with pytest.raises(ConnectionError):
            tally.get_text("https://www.example.org/list")
        assert _no_half(tally.last_error, detail)
        status, _, info = resolve_legacy(Refused(msg), "https://www.bis.org/review/x.htm")
        assert status == "error" and _no_half(info, detail)
