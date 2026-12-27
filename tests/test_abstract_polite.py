"""TASK-175: PoliteFetcher (delay per host, robots.txt, challenges, host stop)."""
from __future__ import annotations

import pytest

from cb_corpus.config import Config
from cb_corpus.http import Fetcher
from cb_corpus.polite import FetchFailed, FetchRefused, PoliteFetcher


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None, url="", history=()):
        self.status_code = status
        self._body = body
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.url = url
        self.history = list(history)

    def iter_content(self, chunk_size=65536):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i:i + chunk_size]

    def close(self):
        pass


class FakeSession:
    """Scripted answers per URL (a list is consumed in order; the last one
    repeats). `calls` records (url, allow_redirects)."""

    def __init__(self, script):
        self.script = script
        self.calls = []
        self.headers = {}

    def get(self, url, timeout=None, allow_redirects=True, stream=False):
        self.calls.append((url, allow_redirects))
        answer = self.script.get(url)
        if answer is None:
            return FakeResponse(404, b"not found", url=url)
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(answer, Exception):
            raise answer
        answer.url = answer.url or url
        return answer


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.slept.append(round(s, 3))
        self.now += s


def _polite(script, *, min_delay=2.0, stop_after=5):
    f = Fetcher(Config(max_retries=3))
    f.session = FakeSession(script)
    clock = Clock()
    p = PoliteFetcher(f, min_delay=min_delay, stop_after_refusals=stop_after,
                      challenge_headers=("x-amzn-waf-action",), clock=clock, sleep=clock.sleep)
    return p, f.session, clock


ROBOTS_OK = FakeResponse(200, b"User-agent: *\nDisallow:\n")
A = "https://a.example/"
B = "https://b.example/"


def test_delay_per_host():
    p, s, clock = _polite({A + "robots.txt": ROBOTS_OK, B + "robots.txt": ROBOTS_OK,
                           A + "1": FakeResponse(200, b"one"), A + "2": FakeResponse(200, b"two"),
                           B + "1": FakeResponse(200, b"bee")})
    p.fetch(A + "1")
    t0 = clock.now
    p.fetch(B + "1")                      # other host: no wait for A's budget
    p.fetch(A + "2")                      # same host: waits up to 2 s after A+1
    assert clock.now - t0 >= 2.0 - 1e-9
    hits = [u for u, _ in s.calls if not u.endswith("robots.txt")]
    assert hits == [A + "1", B + "1", A + "2"]


def test_robots_disallow_never_fetches():
    p, s, _ = _polite({A + "robots.txt": FakeResponse(200, b"User-agent: *\nDisallow: /private/\n")})
    with pytest.raises(FetchRefused) as exc:
        p.fetch(A + "private/paper.pdf")
    assert exc.value.reason == "robots-disallowed"
    assert [u for u, _ in s.calls] == [A + "robots.txt"]
    assert not p.allowed(A + "private/x")
    assert p.allowed(A + "public/x")


def test_robots_missing_means_allowed():
    p, s, _ = _polite({A + "paper.pdf": FakeResponse(200, b"%PDF")})
    assert p.fetch(A + "paper.pdf").body == b"%PDF"
    assert p.notes and "robots" in p.notes[0]


def test_robots_read_once_per_host():
    p, s, _ = _polite({A + "robots.txt": ROBOTS_OK, A + "1": FakeResponse(200, b"x"),
                       A + "2": FakeResponse(200, b"y")})
    p.fetch(A + "1")
    p.fetch(A + "2")
    assert [u for u, _ in s.calls].count(A + "robots.txt") == 1


def test_challenge_header_is_failure_not_retried():
    waf = FakeResponse(202, b"", headers={"x-amzn-waf-action": "challenge"})
    p, s, _ = _polite({A + "robots.txt": ROBOTS_OK, A + "record/1": waf})
    with pytest.raises(FetchRefused) as exc:
        p.fetch(A + "record/1")
    assert exc.value.reason == "challenge"
    assert [u for u, _ in s.calls].count(A + "record/1") == 1


def test_empty_202_is_failure():
    p, _, _ = _polite({A + "robots.txt": ROBOTS_OK, A + "x": FakeResponse(202, b"")})
    with pytest.raises(FetchRefused) as exc:
        p.fetch(A + "x")
    assert exc.value.reason == "challenge"


def test_real_fetcher_403_counted_once_and_waf_seen():
    p, s, _ = _polite({A + "robots.txt": ROBOTS_OK, A + "x": FakeResponse(403, b"no")})
    with pytest.raises(FetchFailed) as exc:
        p.fetch(A + "x")
    assert exc.value.status == 403
    assert [u for u, _ in s.calls].count(A + "x") == 1        # never retried
    assert p.refusals(A) == 1


def test_5xx_is_retried():
    p, s, _ = _polite({A + "robots.txt": ROBOTS_OK,
                       A + "x": [FakeResponse(503, b""), FakeResponse(200, b"ok")]})
    assert p.fetch(A + "x").body == b"ok"
    assert [u for u, _ in s.calls].count(A + "x") == 2


def test_other_4xx_fails_without_counting():
    p, _, _ = _polite({A + "robots.txt": ROBOTS_OK, A + "x": FakeResponse(404, b"")})
    with pytest.raises(FetchFailed) as exc:
        p.fetch(A + "x")
    assert exc.value.status == 404
    assert p.refusals(A) == 0


def test_host_stopped_after_n_refusals():
    script = {A + "robots.txt": ROBOTS_OK, A + "ok": FakeResponse(200, b"ok")}
    for i in range(10):
        script[A + f"r{i}"] = FakeResponse(429, b"")
    p, s, _ = _polite(script, stop_after=3)
    for i in range(2):
        with pytest.raises(FetchFailed):
            p.fetch(A + f"r{i}")
    p.fetch(A + "ok")                                  # a success resets the count
    for i in range(2, 5):
        with pytest.raises(FetchFailed):
            p.fetch(A + f"r{i}")
    with pytest.raises(FetchRefused) as exc:
        p.fetch(A + "r5")
    assert exc.value.reason == "host-stopped"
    assert A + "r5" not in [u for u, _ in s.calls]
    assert p.stopped_hosts == {"a.example"}


def test_redirect_not_followed_on_request():
    loc = FakeResponse(302, b"", headers={"Location": "https://c.example/record/9"})
    p, s, _ = _polite({"https://doi.example/robots.txt": ROBOTS_OK,
                       "https://doi.example/10.1/x": loc})
    page = p.fetch("https://doi.example/10.1/x", allow_redirects=False)
    assert page.status == 302 and page.headers["location"] == "https://c.example/record/9"
    assert s.calls[-1] == ("https://doi.example/10.1/x", False)


def test_get_bytes_and_text_raise_on_non_2xx():
    p, _, _ = _polite({A + "robots.txt": ROBOTS_OK,
                       A + "p.pdf": FakeResponse(200, b"%PDF-1.4", headers={
                           "Content-Type": "application/pdf; charset=x"}),
                       A + "t": FakeResponse(200, "héllo".encode())})
    assert p.get_bytes(A + "p.pdf") == (b"%PDF-1.4", "application/pdf")
    assert p.get_text(A + "t") == "héllo"


def test_before_render_applies_robots_and_delay():
    p, s, clock = _polite({A + "robots.txt": FakeResponse(200, b"User-agent: *\nDisallow: /no/\n"),
                           A + "page": FakeResponse(200, b"x")})
    p.fetch(A + "page")
    t0 = clock.now
    p.before_render(A + "page")
    assert clock.now - t0 >= 2.0 - 1e-9
    with pytest.raises(FetchRefused):
        p.before_render(A + "no/page")



def test_host_timeout_override():
    seen = []

    class S(FakeSession):
        def get(self, url, timeout=None, allow_redirects=True, stream=False):
            seen.append((url, timeout))
            return super().get(url, timeout, allow_redirects, stream)
    f = Fetcher(Config(max_retries=1))
    f.session = S({"https://web.archive.org/robots.txt": ROBOTS_OK,
                   "https://web.archive.org/cdx": FakeResponse(200, b"[]"),
                   A + "robots.txt": ROBOTS_OK, A + "x": FakeResponse(200, b"x")})
    p = PoliteFetcher(f, min_delay=0, sleep=lambda s: None,
                      host_timeouts={"web.archive.org": 300})
    p.fetch("https://web.archive.org/cdx")
    p.fetch(A + "x")
    assert ("https://web.archive.org/cdx", (30.0, 300.0)) in seen
    assert (A + "x", 30.0) in seen


def test_redirect_hops_go_through_robots_and_delay():
    hop = FakeResponse(302, b"", headers={"Location": "https://c.example/private/x"})
    p, s, _ = _polite({A + "robots.txt": ROBOTS_OK, A + "go": hop,
                       "https://c.example/robots.txt": FakeResponse(
                           200, b"User-agent: *\nDisallow: /private/\n")})
    with pytest.raises(FetchRefused) as exc:
        p.fetch(A + "go")
    assert exc.value.reason == "robots-disallowed"
    assert "https://c.example/private/x" not in [u for u, _ in s.calls]


def test_redirect_followed_by_hand():
    hop = FakeResponse(301, b"", headers={"Location": "/new"})
    p, s, _ = _polite({A + "robots.txt": ROBOTS_OK, A + "old": hop,
                       A + "new": FakeResponse(200, b"ok")})
    page = p.fetch(A + "old")
    assert page.body == b"ok" and page.final_url == A + "new" and page.redirected
    assert all(flag is False for u, flag in s.calls if not u.endswith("robots.txt"))
