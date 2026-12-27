"""TASK-175 (`abstract-pdfs`): polite fetching for one campaign (spec D7, §6).

`PoliteFetcher` uses the project's `Fetcher` session and Config (same
User-Agent, timeouts, download deadline, retries of 5xx and network errors)
but makes its own requests, so that every answer's status and headers are
visible. It adds, per host:

* a delay of `min_delay` seconds between requests (default 2.0; the nightly
  sync's `Config.min_delay_seconds` is not changed);
* robots.txt, read once per host with our User-Agent: a disallowed URL is
  refused (`robots-disallowed`) and never requested; a robots.txt that is
  missing or unreachable means allowed, and is noted in `notes`;
* a challenge answer (one of `challenge_headers`, e.g. AWS WAF's
  `x-amzn-waf-action`, or a 202 with an empty body) is a failure
  (`challenge`): never retried, never worked around;
* 403 and 429 are not retried (unlike `Fetcher`, which retries them 3 times):
  each refusal (403, 429, challenge) counts once; after `stop_after_refusals`
  in a row on one host, the host is stopped and every later request to it
  fails at once (`host-stopped`). A success resets the count.

Nothing here changes the nightly sync's fetcher.
"""
from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from typing import Callable, Iterable, Optional
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from .http import Fetcher, decode_text

REFUSAL_STATUSES = (403, 429)


class FetchRefused(Exception):
    """Not requested, or refused by the server: `.reason` is one of
    `robots-disallowed`, `challenge`, `host-stopped`."""

    def __init__(self, url: str, reason: str):
        super().__init__(f"{reason}: {url}")
        self.url, self.reason = url, reason


class FetchFailed(Exception):
    """The request failed: `.status` is the HTTP status (None for a network
    error or a timeout after the retries)."""

    def __init__(self, url: str, status: Optional[int], detail: str = ""):
        super().__init__(f"HTTP {status if status is not None else '-'} {detail}: {url}".strip())
        self.url, self.status = url, status


@dataclass
class Page:
    url: str                  # the URL asked for
    final_url: str            # after redirects (== url when not followed)
    status: int
    headers: dict             # lower-case names
    body: bytes
    redirected: bool = False

    @property
    def mime(self) -> str:
        return (self.headers.get("content-type") or "").split(";", 1)[0].strip().lower()


def _origin(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


class PoliteFetcher:
    def __init__(self, fetcher: Fetcher, *, min_delay: float = 2.0,
                 stop_after_refusals: int = 5,
                 challenge_headers: Iterable[str] = ("x-amzn-waf-action",),
                 host_timeouts: Optional[dict] = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        if min_delay < 0:
            raise ValueError("min_delay must be >= 0")
        if stop_after_refusals < 1:
            raise ValueError("stop_after_refusals must be >= 1")
        self.fetcher = fetcher
        self.cfg = fetcher.cfg
        self.min_delay = min_delay
        self.stop_after = stop_after_refusals
        self.challenge_headers = tuple(h.lower() for h in challenge_headers)
        # host -> seconds, used as both the read timeout and the total download
        # deadline (web.archive.org CDX answers a large prefix in ~100 s).
        self.host_timeouts = {k.lower(): float(v) for k, v in (host_timeouts or {}).items()}
        self.clock, self.sleep = clock, sleep
        self._last: dict[str, float] = {}
        self._robots: dict[str, Optional[RobotFileParser]] = {}
        self._refusals: dict[str, int] = {}
        self.stopped_hosts: set[str] = set()
        self.notes: list[str] = []

    # -- per host ----------------------------------------------------------
    def _wait(self, host: str) -> None:
        last = self._last.get(host)
        if last is not None:
            wait = self.min_delay - (self.clock() - last)
            if wait > 0:
                self.sleep(wait)
        self._last[host] = self.clock()

    def refusals(self, url_or_origin: str) -> int:
        return self._refusals.get(urlsplit(url_or_origin).netloc.lower(), 0)

    def _robots_for(self, url: str) -> Optional[RobotFileParser]:
        origin = _origin(url)
        if origin in self._robots:
            return self._robots[origin]
        parser: Optional[RobotFileParser] = None
        robots_url = origin + "/robots.txt"
        try:
            page = self._request(robots_url, allow_redirects=True, count=False)
            if 200 <= page.status < 300:
                parser = RobotFileParser()
                parser.parse(decode_text(page.body).splitlines())
            else:
                self.notes.append(f"robots.txt HTTP {page.status} at {origin}: all allowed")
        except (FetchFailed, FetchRefused) as exc:
            self.notes.append(f"robots.txt unreadable at {origin} ({exc}): all allowed")
        self._robots[origin] = parser
        return parser

    def allowed(self, url: str) -> bool:
        parser = self._robots_for(url)
        return parser is None or parser.can_fetch(self.cfg.user_agent, url)

    def _gate(self, url: str) -> str:
        host = urlsplit(url).netloc.lower()
        if host in self.stopped_hosts:
            raise FetchRefused(url, "host-stopped")
        if not self.allowed(url):
            raise FetchRefused(url, "robots-disallowed")
        return host

    def _refused(self, host: str) -> None:
        n = self._refusals.get(host, 0) + 1
        self._refusals[host] = n
        if n >= self.stop_after:
            if host not in self.stopped_hosts:
                print(f"[abstract-pdfs] {host}: {n} refusals in a row, host stopped",
                      file=sys.stderr, flush=True)
            self.stopped_hosts.add(host)

    # -- requests ----------------------------------------------------------
    def _request(self, url: str, *, allow_redirects: bool, count: bool = True) -> Page:
        host = urlsplit(url).netloc.lower()
        last: Optional[Exception] = None
        for attempt in range(max(self.cfg.max_retries, 1)):
            self._wait(host)
            slow = self.host_timeouts.get(host)
            try:
                r = self.fetcher.session.get(url, timeout=(self.cfg.timeout, slow) if slow
                                             else self.cfg.timeout,
                                             allow_redirects=allow_redirects, stream=True)
                deadline = time.monotonic() + (slow or self.cfg.download_timeout)
                chunks: list[bytes] = []
                for chunk in r.iter_content(chunk_size=65536):
                    chunks.append(chunk)
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"download exceeded {slow or self.cfg.download_timeout}s")
                body = b"".join(chunks)
                headers = {k.lower(): v for k, v in r.headers.items()}
                status = int(r.status_code)
                r.close()
                self._last[host] = self.clock()        # the delay counts from the end
            except Exception as exc:  # noqa: BLE001 - network errors are retried
                last = exc
                self.sleep(2 ** attempt)
                continue
            if any(h in headers for h in self.challenge_headers) or (status == 202 and not body):
                if count:
                    self._refused(host)
                raise FetchRefused(url, "challenge")
            if status >= 500:
                last = FetchFailed(url, status)
                self.sleep(2 ** attempt)
                continue
            if status in REFUSAL_STATUSES:
                if count:
                    self._refused(host)
                raise FetchFailed(url, status)
            if status >= 400:
                raise FetchFailed(url, status)
            if count:
                self._refusals[host] = 0
            final = str(getattr(r, "url", "") or url)
            return Page(url=url, final_url=final, status=status, headers=headers, body=body,
                        redirected=bool(getattr(r, "history", None)) or final != url)
        if isinstance(last, FetchFailed):
            raise last
        raise FetchFailed(url, None, f"after retries ({type(last).__name__}: {last})")

    def fetch(self, url: str, *, allow_redirects: bool = True,
              max_redirects: int = 10) -> Page:
        """One polite request. Raises FetchRefused (not requested, challenge,
        stopped host) or FetchFailed (4xx, or 5xx / network after retries).
        With allow_redirects=False a 3xx is returned as is (status, location).
        Redirects are followed here, hop by hop, so that every hop goes
        through robots.txt, the stopped-host check and its host's delay."""
        self._gate(url)
        page = self._request(url, allow_redirects=False)
        if not allow_redirects:
            return page
        current, hops = url, 0
        while 300 <= page.status < 400 and page.headers.get("location"):
            hops += 1
            if hops > max_redirects:
                raise FetchFailed(url, None, f"more than {max_redirects} redirects")
            current = urljoin(current, page.headers["location"])
            self._gate(current)
            page = self._request(current, allow_redirects=False)
        page.url, page.final_url, page.redirected = url, current, hops > 0
        return page

    def get_bytes(self, url: str) -> tuple[bytes, str]:
        page = self.fetch(url)
        return page.body, page.mime

    def get_text(self, url: str) -> str:
        return decode_text(self.fetch(url).body)

    def before_render(self, url: str) -> None:
        """Robots, stopped host and the per-host delay, before Chrome fetches
        `url` itself. Call `after_render` when Chrome is done."""
        host = self._gate(url)
        self._wait(host)

    def after_render(self, url: str) -> None:
        """The host's delay counts from the end of the render."""
        self._last[urlsplit(url).netloc.lower()] = self.clock()
