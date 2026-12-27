"""Replay the TASK-175 fixtures (tests/fixtures/abstract_pdfs/index.json) as a
requests-like session, so tests drive the real PoliteFetcher. Redirects are
followed through the index when allow_redirects=True; an unknown URL is a 404.
Extra answers can be added per test with `add(url, status, body, headers)`."""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urljoin

from cb_corpus.config import Config
from cb_corpus.http import Fetcher
from cb_corpus.polite import PoliteFetcher

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "abstract_pdfs"


class _Resp:
    def __init__(self, status, body, headers, url, history):
        self.status_code, self._body, self.url, self.history = status, body, url, history
        self.headers = {k.lower(): v for k, v in headers.items()}

    def iter_content(self, chunk_size=65536):
        yield self._body

    def close(self):
        pass


class FixtureSession:
    def __init__(self):
        self.index = json.loads((FIXTURES / "index.json").read_text())
        self.extra: dict[str, tuple[int, bytes, dict]] = {}
        self.calls: list[str] = []
        self.headers = {}

    def add(self, url, status=200, body=b"", headers=None):
        self.extra[url] = (status, body, headers or {})

    def _one(self, url):
        if url in self.extra:
            return self.extra[url]
        e = self.index.get(url)
        if e is None:
            return 404, b"not found", {}
        return e["status"], (FIXTURES / e["file"]).read_bytes(), e["headers"]

    def get(self, url, timeout=None, allow_redirects=True, stream=False):
        self.calls.append(url)
        history = []
        status, body, headers = self._one(url)
        current = url
        while allow_redirects and status in (301, 302, 303, 307, 308):
            loc = {k.lower(): v for k, v in headers.items()}.get("location")
            if not loc:
                break
            history.append(current)
            current = urljoin(current, loc)
            status, body, headers = self._one(current)
        return _Resp(status, body, headers, current, history)


def polite_over_fixtures(**kw) -> tuple[PoliteFetcher, FixtureSession]:
    f = Fetcher(Config(max_retries=1))
    session = FixtureSession()
    f.session = session
    p = PoliteFetcher(f, min_delay=0.0, stop_after_refusals=kw.get("stop_after", 5),
                      sleep=lambda s: None)
    return p, session
