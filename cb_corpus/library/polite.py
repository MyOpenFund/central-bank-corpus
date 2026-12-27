"""HTTP for the public package: one request at a time, robots.txt obeyed.

The harvester's client (cb_corpus/http.py) is made for one identified operator:
it ignores robots.txt and waits half a second. This one is for anybody's machine.
"""
from __future__ import annotations

import hashlib
import math
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urljoin, urlsplit

import requests
from protego import Protego

from .. import __version__

TOOL = "myopenfund-central-bank-corpus"
HOME = "https://github.com/MyOpenFund/central-bank-corpus"
_ROBOTS_BYTES = 512 * 1024      # RFC 9309 asks to read at least 500 KiB
_ROBOTS_REDIRECTS = 5           # and to follow at least five redirects
_CHUNK = 65536


def user_agent() -> str:
    """Names the tool, never a person."""
    return f"{TOOL}/{__version__} (+{HOME})"


@dataclass(frozen=True)
class Politeness:
    delay_seconds: float = 2.0          # between two requests to a host; at least 1
    retries: int = 2                    # after a 429, a 5xx or a network error
    max_retry_after: float = 300.0      # a host asking for a longer wait is left alone
    max_crawl_delay: float = 300.0      # the same, for the delay its robots.txt asks for
    max_consecutive_failures: int = 5   # then the host is left alone for this run
    max_redirects: int = 10
    timeout: float = 30.0               # without a byte
    download_timeout: float = 300.0     # for a whole document
    max_bytes: int = 500_000_000

    def __post_init__(self) -> None:
        for name, low in (("retries", 0), ("max_consecutive_failures", 1),
                          ("max_redirects", 0), ("max_bytes", 1)):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int) or v < low:
                raise ValueError(f"{name} must be a whole number, {low} or more, got {v!r}")
        for name, low in (("delay_seconds", 1), ("max_retry_after", 0), ("max_crawl_delay", 0),
                          ("timeout", 1), ("download_timeout", 1)):
            v = getattr(self, name)
            if (isinstance(v, bool) or not isinstance(v, (int, float))
                    or not math.isfinite(v) or v < low):
                raise ValueError(f"{name} must be a number of seconds, {low} or more, got {v!r}")


class FetchFailed(Exception):
    """This link gave no document."""


class Gone(FetchFailed):
    """404 or 410: the link is dead."""


class RobotsForbids(FetchFailed):
    """The site's robots.txt asks not to read this link."""


class HostStopped(Exception):
    """This host is left alone for the rest of the run."""


@dataclass(frozen=True)
class Answer:
    path: Path
    size: int
    sha256: str
    mime: str
    url: str        # where it was in the end
    asked: str      # the link asked for

    @property
    def moved(self) -> bool:
        """The site sent us to another page: more than http to https, a host
        name or a final slash."""
        a, b = urlsplit(self.asked), urlsplit(self.url)
        return (a.path.rstrip("/"), a.query) != (b.path.rstrip("/"), b.query)


@dataclass
class _Host:
    ready_at: float = -math.inf
    delay: float = 0.0
    robots: Optional[Protego] = None
    failures: int = 0


class _TooBig(Exception):
    pass


def host_name(url: str) -> str:
    """Host name of an http(s) link; FetchFailed for anything else."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        host = None
    if not host or parts.scheme not in ("http", "https"):
        raise FetchFailed(f"not a web link: {url!r}")
    return host.lower()


class PoliteClient:
    def __init__(self, politeness: Politeness = Politeness(), session=None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 wall: Callable[[], float] = time.time):
        self.politeness = politeness
        self.session = session if session is not None else requests.Session()
        self.session.headers["User-Agent"] = user_agent()
        self._clock, self._sleep, self._wall = clock, sleep, wall
        self._hosts: dict[str, _Host] = {}
        #: host -> why it is left alone.
        self.stopped: dict[str, str] = {}

    # -- public -------------------------------------------------------------

    def get(self, url: str, into: Path) -> Answer:
        """Fetch `url` into the file `into`, each redirect under its host's rules."""
        here = url
        for _ in range(self.politeness.max_redirects + 1):
            try:
                host = self._open_host(here)
            except HostStopped as exc:
                if host_name(here) != host_name(url):
                    # A redirector (doi.org) whose links lead to a host left alone
                    # must not be asked for every one of them.
                    self._count(url, f"its links lead to {exc}")
                raise
            if not host.robots.can_fetch(here, TOOL):
                raise RobotsForbids(f"robots.txt of {host_name(here)} asks not to read it")
            status, headers, body = self._request(here, into)
            if status in (301, 302, 303, 307, 308):
                here = self._target(here, headers)
                continue
            if status in (404, 410):
                host.failures = 0
                raise Gone(f"HTTP {status}")
            if status != 200:
                self._failed(here, "HTTP 202 (often a robot check)" if status == 202
                             else f"HTTP {status}")
            mime = (headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            return Answer(into, body[0], body[1], mime, here, url)
        self._failed(here, f"more than {self.politeness.max_redirects} redirects")

    def judge(self, answer: Answer, good: bool) -> None:
        """Say whether an answer was the document. Pages sent instead of documents
        count as failures of the host (a bot wall answers 200), except when the
        link has moved to another page: there the host does not refuse."""
        host = self._hosts[host_name(answer.url)]
        if good:
            host.failures = 0
        elif not answer.moved:
            self._count(answer.url, "pages sent instead of documents")

    # -- one host -----------------------------------------------------------

    def _open_host(self, url: str) -> _Host:
        name = host_name(url)
        if name in self.stopped:
            raise HostStopped(f"{name}: {self.stopped[name]}")
        host = self._host(name)
        if host.robots is None:
            host.robots = self._read_robots(url, name)
            asked = float(host.robots.crawl_delay(TOOL) or 0)
            if asked > self.politeness.max_crawl_delay:
                self._stop(name, f"its robots.txt asks for {asked:.0f} s between two requests")
            host.delay = max(host.delay, asked)
            host.ready_at = max(host.ready_at, self._clock() + host.delay)
        return host

    def _host(self, name: str) -> _Host:
        return self._hosts.setdefault(name, _Host(delay=self.politeness.delay_seconds))

    def _read_robots(self, url: str, name: str) -> Protego:
        """RFC 9309: a 4xx means no rules; a file that cannot be read means stay out."""
        parts = urlsplit(url)
        here = f"{parts.scheme}://{parts.netloc}/robots.txt"
        try:
            for _ in range(_ROBOTS_REDIRECTS + 1):
                status, headers, body = self._request(here, None)
                if status in (301, 302, 303, 307, 308):
                    here = self._target(here, headers)
                    continue
                if status == 200:
                    return Protego.parse(body.decode("utf-8", errors="replace"))
                if 400 <= status < 500 and status != 429:
                    return Protego.parse("")
                raise FetchFailed(f"HTTP {status}")
            return Protego.parse("")
        except (FetchFailed, HostStopped) as exc:
            self._stop(name, f"its robots.txt cannot be read ({exc})")

    def _stop(self, name: str, why: str):
        self.stopped[name] = why
        raise HostStopped(f"{name}: {why}")

    def _count(self, url: str, why: str) -> None:
        name = host_name(url)
        host = self._host(name)
        host.failures += 1
        if host.failures >= self.politeness.max_consecutive_failures:
            self.stopped[name] = f"{host.failures} failures in a row, the last one: {why}"

    def _failed(self, url: str, why: str):
        self._count(url, why)
        raise FetchFailed(why)

    @staticmethod
    def _target(here: str, headers) -> str:
        to = headers.get("location") or ""
        try:
            # Header bytes are read as Latin-1; some sites send raw UTF-8.
            to = to.encode("latin-1").decode("utf-8")
        except UnicodeError:
            pass
        try:
            target = urljoin(here, to) if to else ""
        except ValueError:
            target = ""
        if not target:
            raise FetchFailed("redirect without a target")
        host_name(target)      # http(s) only
        return target

    # -- one request --------------------------------------------------------

    def _request(self, url: str, into: Optional[Path]):
        """(status, headers, body) after retries. The body of a 200 is (size,
        sha256) when written to `into`, its bytes when `into` is None (robots.txt)."""
        name = host_name(url)
        host = self._host(name)
        p = self.politeness
        for attempt in range(p.retries + 1):
            last = attempt == p.retries
            wait = host.ready_at - self._clock()
            if wait > 0:
                self._sleep(wait)
            backoff = p.delay_seconds * 2 ** (attempt + 1)
            reply = None
            try:
                reply = self.session.get(url, stream=True, allow_redirects=False,
                                         timeout=p.timeout)
                status = reply.status_code
                if status == 200:
                    body = self._read_robots_body(reply) if into is None else self._save(reply, into)
                    return status, reply.headers, body
                if status != 429 and status < 500:
                    return status, reply.headers, None
                asked = self._retry_after(reply.headers.get("retry-after"))
                if asked > p.max_retry_after:
                    self._stop(name, f"HTTP {status}, it asks to wait {asked:.0f} s")
                if last and status == 429 and into is not None:
                    self._stop(name, "HTTP 429 (too many requests) after every wait")
                if last:
                    return status, reply.headers, None
                backoff = max(backoff, asked)
            except _TooBig as exc:
                self._failed(url, str(exc))
            except requests.RequestException as exc:
                if last:
                    self._failed(url, f"{type(exc).__name__}: {exc}")
            finally:
                if reply is not None:
                    reply.close()
                host.ready_at = self._clock() + host.delay
            host.ready_at = max(host.ready_at, self._clock() + backoff)
        raise AssertionError("unreachable")

    def _retry_after(self, value: Optional[str]) -> float:
        """Seconds asked for, 0 when not usable."""
        if not value:
            return 0.0
        if value.strip().isdecimal():
            return float(value)
        try:
            return max(0.0, parsedate_to_datetime(value).timestamp() - self._wall())
        except (ValueError, TypeError, OverflowError):
            return 0.0

    def _chunks(self, reply):
        end = self._clock() + self.politeness.download_timeout
        for chunk in reply.iter_content(chunk_size=_CHUNK):
            if self._clock() > end:
                raise requests.Timeout(f"not finished after "
                                       f"{self.politeness.download_timeout:.0f} s")
            yield chunk

    def _save(self, reply, into: Path) -> tuple[int, str]:
        size, digest = 0, hashlib.sha256()
        with into.open("wb") as fh:
            for chunk in self._chunks(reply):
                size += len(chunk)
                if size > self.politeness.max_bytes:
                    raise _TooBig(f"larger than {self.politeness.max_bytes} bytes")
                digest.update(chunk)
                fh.write(chunk)
        return size, digest.hexdigest()

    def _read_robots_body(self, reply) -> bytes:
        body = b""
        for chunk in self._chunks(reply):
            body += chunk
            if len(body) >= _ROBOTS_BYTES:
                break
        return body[:_ROBOTS_BYTES]
