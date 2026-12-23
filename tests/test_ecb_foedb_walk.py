"""One walk of the ECB foedb publications DB per adapter (TASK-78).

D1, D2 and C2 all come from the same `publications.en` DB. Each used to walk
it on its own, so a nightly sync read the whole DB three times. The ECB
adapter now shares one walk between them: the first walk is kept and replayed
for a later type whose `since` it covers; a walk that failed or was not read
to its end is never replayed.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from cb_corpus.adapters.base import get_adapter
from cb_corpus.sources.ecb_foedb import (FOEDB_DB, TYPES_DB, PublicationsWalk,
                                         discover_ecb_interviews, discover_ecb_wp)
from cb_corpus.taxonomy import DocType

HEADER = ["pub_timestamp", "type", "documentTypes", "publicationProperties"]
VERSIONS = f"{FOEDB_DB}/versions.json"


def _ts(y, m, d):
    return int(datetime(y, m, d, 11, tzinfo=ZoneInfo("Europe/Berlin")).timestamp())


def _wp(n, y, m, d):
    return [_ts(y, m, d), 2, [f"/pub/pdf/scpwps/ecb.wp{n}~ab12cd34.en.pdf"], {"Title": f"WP {n}"}]


def _op(n, y, m, d):
    return [_ts(y, m, d), 3, [f"/pub/pdf/scpops/ecb.op{n}.en.pdf"], {"Title": f"OP {n}"}]


def _iv(tag, y, m, d):
    return [_ts(y, m, d), 27, [f"/press/inter/date/{y}/html/ecb.in{tag}.en.html"],
            {"Title": f"Interview {tag}"}]


# Newest first, as foedb serves it; two records per chunk.
RECORDS = [_wp(3300, 2026, 12, 1), _iv("a", 2026, 11, 20),
           _op(390, 2026, 6, 1), _wp(3200, 2025, 3, 1),
           _iv("b", 2024, 5, 5), _op(380, 2023, 1, 1)]


class Fetcher:
    """Exact URL -> text; records every request; `fail` maps a URL to an
    exception raised the first time (or every time with `always`)."""

    def __init__(self, fail=None, always=False):
        self.requested: list[str] = []
        self.fail = dict(fail or {})
        self.always = always
        chunks = [RECORDS[i:i + 2] for i in range(0, len(RECORDS), 2)]
        self.pages = {
            VERSIONS: json.dumps([{"version": "1", "hash": "ph"}]),
            f"{FOEDB_DB}/1/ph/metadata.json": json.dumps(
                {"total_records": len(RECORDS), "chunk_size": 2, "header": HEADER}),
            f"{TYPES_DB}/versions.json": json.dumps([{"version": "1", "hash": "th"}]),
            f"{TYPES_DB}/1/th/metadata.json": json.dumps(
                {"total_records": 1, "chunk_size": 250,
                 "header": ["id_publication_type", "publication_name"]}),
            f"{TYPES_DB}/1/th/data/0/chunk_0.json": json.dumps([27, "ECB Interview"]),
        }
        for i, c in enumerate(chunks):
            self.pages[f"{FOEDB_DB}/1/ph/data/0/chunk_{i}.json"] = json.dumps(
                [v for rec in c for v in rec])

    def get_text(self, url, *a, **k):
        self.requested.append(url)
        if url in self.fail:
            exc = self.fail[url] if self.always else self.fail.pop(url)
            raise exc
        if url not in self.pages:
            raise AssertionError(f"unexpected url {url}")
        return self.pages[url]

    def walks(self):
        return self.requested.count(VERSIONS)

    def chunks(self):
        return sum("/1/ph/data/0/chunk_" in u for u in self.requested)


def _urls(recs):
    return [r.document_url for r in recs]


def _native(adapter, doc_type, since=None):
    return list(adapter.discover(doc_type, since=since, native_only=True))


def test_one_night_walks_the_publications_db_once():
    f = Fetcher()
    ad = get_adapter("ecb", f)
    got = list(ad.discover_all(scope=(DocType.D1, DocType.D2, DocType.C2), native_only=True))
    assert f.walks() == 1 and f.chunks() == 3
    # Same records, in the same order, as three separate walks give.
    ref = Fetcher()
    expect = ([r for r in discover_ecb_wp(ref) if r.doc_type == DocType.D1]
              + [r for r in discover_ecb_wp(ref) if r.doc_type == DocType.D2]
              + list(discover_ecb_interviews(ref)))
    assert _urls(got) == _urls(expect) and len(got) == 6
    assert ref.walks() == 3
    assert ad.errors == []


def test_a_nightly_sync_with_one_dated_since_walks_once():
    # The nightly path: discover_all passes the same dated `since` to every
    # type, so the second and third readers replay (since == kept since).
    f = Fetcher()
    ad = get_adapter("ecb", f)
    got = list(ad.discover_all(scope=(DocType.C2, DocType.D1, DocType.D2),
                               since=date(2026, 1, 1), native_only=True))
    assert len(got) == 3 and f.walks() == 1 and f.chunks() == 2
    assert ad.errors == []


def test_a_stricter_since_replays_the_kept_walk():
    f = Fetcher()
    ad = get_adapter("ecb", f)
    assert len(_native(ad, DocType.D1)) == 2                    # full walk
    d2 = _native(ad, DocType.D2, since=date(2025, 1, 1))
    assert _urls(d2) == ["https://www.ecb.europa.eu/pub/pdf/scpops/ecb.op390.en.pdf"]
    assert f.walks() == 1


def test_a_wider_since_walks_again():
    f = Fetcher()
    ad = get_adapter("ecb", f)
    assert len(_native(ad, DocType.D1, since=date(2026, 1, 1))) == 1
    assert f.chunks() == 2                                      # early stop in chunk 1
    assert len(_native(ad, DocType.D2)) == 2                    # needs the older records
    assert f.walks() == 2
    # ...and that full walk is now the kept one.
    assert len(list(ad.discover(DocType.C2, since=None, native_only=True))) == 2
    assert f.walks() == 2


def test_a_failed_walk_is_not_replayed():
    chunk1 = f"{FOEDB_DB}/1/ph/data/0/chunk_1.json"
    f = Fetcher(fail={chunk1: RuntimeError("HTTP 503")})
    ad = get_adapter("ecb", f)
    seen = []
    with pytest.raises(RuntimeError):
        for r in ad.discover(DocType.D1, native_only=True):
            seen.append(r)
    assert _urls(seen) == ["https://www.ecb.europa.eu/pub/pdf/scpwps/ecb.wp3300~ab12cd34.en.pdf"]
    # The next type walks again (the blip is gone) and gets everything.
    assert len(_native(ad, DocType.D2)) == 2
    assert f.walks() == 2


def test_a_walk_closed_early_is_not_replayed():
    f = Fetcher()
    ad = get_adapter("ecb", f)
    gen = ad.discover(DocType.D1, native_only=True)
    next(gen)
    gen.close()
    assert len(_native(ad, DocType.D2)) == 2
    assert f.walks() == 2


def test_a_new_adapter_walks_again():
    # A new round of `pipeline.run` makes a new adapter: it reads the DB again.
    f = Fetcher()
    _native(get_adapter("ecb", f), DocType.D1)
    _native(get_adapter("ecb", f), DocType.D1)
    assert f.walks() == 2


def test_a_walk_that_keeps_failing_is_tried_by_each_type():
    # The foedb walkers fail loudly (they raise); nothing is kept, so each type
    # tries the live DB on its own, as before.
    f = Fetcher(fail={VERSIONS: RuntimeError("HTTP 403")}, always=True)
    ad = get_adapter("ecb", f)
    for dt in (DocType.D1, DocType.D2):
        with pytest.raises(RuntimeError):
            _native(ad, dt)
    assert f.walks() == 2


def test_the_walk_object_alone():
    f = Fetcher()
    w = PublicationsWalk()
    assert len(list(w.records(f, None))) == 6
    assert len(list(w.records(f, date(2026, 1, 1)))) == 3      # wp3300, iv a, op390
    assert len(list(w.records(f, None))) == 6
    assert f.walks() == 1
    # discover_ecb_wp reads through the same kept walk.
    assert [d.date for d in discover_ecb_wp(f, since=date(2026, 1, 1), walk=w)] == [date(2026, 12, 1),
                                                                              date(2026, 6, 1)]
    assert f.walks() == 1


def test_an_undated_record_never_stops_the_walk_or_its_replay():
    f = Fetcher()
    undated = [None, 2, ["/pub/pdf/scpwps/ecb.wp1~ab12cd34.en.pdf"], {"Title": "WP 1"}]
    RECORDS_UNDATED = [RECORDS[0], undated, *RECORDS[1:]]
    flat = [v for rec in RECORDS_UNDATED for v in rec]
    f.pages[f"{FOEDB_DB}/1/ph/metadata.json"] = json.dumps(
        {"total_records": len(RECORDS_UNDATED), "chunk_size": len(RECORDS_UNDATED),
         "header": HEADER})
    f.pages[f"{FOEDB_DB}/1/ph/data/0/chunk_0.json"] = json.dumps(flat)
    w = PublicationsWalk()
    first = [r.title for r in discover_ecb_wp(f, since=date(2026, 1, 1), walk=w)]
    again = [r.title for r in discover_ecb_wp(f, since=date(2026, 6, 1), walk=w)]
    assert first == again == ["WP 3300", "WP 1", "OP 390"]
    assert f.walks() == 1
